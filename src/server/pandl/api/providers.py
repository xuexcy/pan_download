"""各家网盘的「我们接到哪一步了」。

`api/shares.py` 只负责认链接（这是哪家的分享、ID 是多少），不负责「能不能下」。
这份表负责后者：谁能处理分享（读分享 → 转存 → 建任务）、谁能直连（不走 OpenList
流量直接拿官方直链）、这家的分享要不要先转存进自己的盘（网盘页「分享文件」那一列），
以及「还没接的那家，差的是什么」。

为什么单独一份：这句话原来散在三处——接口报错（`web/common.py`）、网盘页粘贴分享
的提示（`web/drives_routes.py`）、设置页的直连开关（`infra/settings.py`）。每接一家
就要改三个地方，久了口径就对不上，用户看到的是三种说法。现在只在这里写一次。

接一家的顺序（照夸克的样子）：
1. 在 `api/` 下加协议客户端（只管 HTTP 和签名，不认识"任务"）；
2. 在 `pool/` 下加账号壳（把挂载路径翻成那家的目录 fid、取直链）；
3. 把这里的 `shares` / `direct` 打开，`needs` 写清要什么凭据。
"""

from __future__ import annotations

from dataclasses import dataclass

from .shares import ShareRef


@dataclass(frozen=True)
class Adapter:
    """一家网盘在我们这里的接线进度。"""

    provider: str
    label: str
    shares: bool = False  # 能处理分享链接：读分享、转存、建任务
    direct: bool = False  # 能直连：官方直链，流量不经过 OpenList
    # 这家的直连为什么不对用户开放：写了就不再出现在「下载链接提供方」里，配置里硬开也会被拒。
    # 空串 = 能选。
    direct_off: str = ""
    # 处理这家的分享时，文件要不要先转存进自己的盘（转存占这块盘的空间、下完要删）。
    # None = 还没确认，别猜——没验证过的一律说"待确认"。
    share_transfer: bool | None = None
    # 分享里的文件能不能不转存、直接用登录会话取直链（天翼验过，其他家还没验）。
    share_direct: bool = False
    share_note: str = ""  # 「分享文件」那一格悬停时的说明：为什么这样、还有没有别的路
    needs: str = ""  # 接通需要什么凭据
    todo: str = ""  # 还没写的是什么

    @property
    def reason(self) -> str:
        """「这家的分享还没接」的一句话，带上下一步该干嘛。"""

        if self.shares:
            return ""
        tail = f"要 {self.needs} 才能接通" if self.needs else "还没接"
        body = f"，{self.todo}" if self.todo else ""
        return (
            f"{self.label}的分享还没接（{tail}{body}）。"
            "现在可以先把要下的东西放进 OpenList 的挂载里，再按「已挂载路径」建任务"
        )


ADAPTERS: dict[str, Adapter] = {
    "quark": Adapter(
        provider="quark",
        label="夸克网盘",
        shares=True,
        direct=True,
        share_transfer=True,
        share_note=(
            "先转存一份副本到 <挂载目录>/<转存目录>/<任务名>/，用副本换直链、下完删。"
            "OpenList 没有夸克分享驱动，这家的分享只能转存。"
        ),
        needs="网页登录后的 Cookie（必须自己填，分享转存和直连都要用）",
    ),
    "aliyun": Adapter(
        provider="aliyun",
        label="阿里云盘",
        shares=True,
        direct=True,
        direct_off=(
            "阿里网页通道对视频文件一律不给直链（category=video 回空 url），视频只能走 OpenList；"
            "普通文件虽然能直连，但同一块盘混两套口径容易误判，所以这一档不对用户开放"
        ),
        share_transfer=True,
        share_note=(
            "先转存一份副本到 <挂载目录>/<转存目录>/<任务名>/，用副本换直链、下完删。"
            "不转存直读分享取不到链：老接口 get_share_link_download_url 已经 410，"
            "拿分享票据问 get_download_url 会被 share_link 权限组挡成 403。"
        ),
        needs="阿里云盘官方 OpenAPI 的 refresh_token（网盘页齿轮里扫码登录）",
    ),
    "tianyi": Adapter(
        provider="tianyi",
        label="天翼云盘",
        shares=True,
        direct=True,
        share_transfer=True,
        share_direct=True,
        share_note=(
            "两条路都通：默认先转存一份副本到 <挂载目录>/<转存目录>/<任务名>/，用副本换直链、下完删；"
            "也可以不转存，直接拿分享里的文件号问 getFileDownloadUrl 要链（B5），一点盘位都不占。"
            "网页端对大于 1 GB 的单文件会引导装客户端，API 侧没有这条限制。"
        ),
        needs="天翼云盘扫码登录后的会话（网盘页齿轮里扫码）",
    ),
    "mobile": Adapter(
        provider="mobile",
        label="移动云盘",
        shares=True,
        direct=True,
        share_transfer=True,
        share_direct=True,
        share_note=(
            "两条路都通：默认先转存一份副本到 <挂载目录>/<转存目录>/<任务名>/，用副本换直链、下完删；"
            "也可以不转存，直接拿分享里的文件号问 dlFromOutLinkV3 要链（B5），一点盘位都不占。"
            "分享接口走的是 share-kd-njs 那个域，请求体要 AES 加密再发。"
        ),
        needs="移动云盘扫码登录后的 authorization",
    ),
    "p115": Adapter(
        provider="p115",
        label="115 网盘",
        share_note="OpenList 有 115 分享驱动，可能能直读分享、不转存；那条路还没接，先按待确认算。",
        needs="115 的网页 Cookie",
        todo="分享转存还没写",
    ),
    "baidu": Adapter(
        provider="baidu",
        label="百度网盘",
        share_note="分享转存还没写，也没验证过。",
        needs="百度网盘的 refresh_token 或网页 Cookie",
        todo="分享转存还没写",
    ),
    "p123": Adapter(
        provider="p123",
        label="123 云盘",
        share_note="OpenList 有 123 分享驱动，可能能直读分享、不转存；那条路还没接，先按待确认算。",
        needs="123 云盘的网页 Cookie",
        todo="分享转存还没写",
    ),
}


def adapter(provider: str) -> Adapter | None:
    return ADAPTERS.get(str(provider or "").strip().lower())


def label_of(provider: str) -> str:
    found = adapter(provider)
    return found.label if found else str(provider or "")


def supports_shares(provider: str) -> bool:
    found = adapter(provider)
    return bool(found and found.shares)


DIRECT_ADAPTERS = ("quark", "aliyun", "tianyi", "mobile")


def has_direct_adapter(provider: str) -> bool:
    return str(provider or "").strip().lower() in DIRECT_ADAPTERS


def supports_direct(provider: str) -> bool:
    found = adapter(provider)
    return bool(found and found.direct and not found.direct_off)


def supports_share_direct(provider: str) -> bool:
    """分享能不能不转存直接取链。"""

    found = adapter(provider)
    return bool(found and found.shares and found.share_direct)


def needs_transfer(provider: str) -> bool | None:
    """处理这家的分享，文件要不要先转存进自己的盘；还没确认的返回 None。"""

    found = adapter(provider)
    return found.share_transfer if found else None


def share_note(provider: str) -> str:
    """「分享文件」那一格的悬浮说明。"""

    found = adapter(provider)
    return found.share_note if found else ""


def share_reason(ref: ShareRef) -> str:
    """这条分享为什么现在还不能建任务；能处理时返回空串。"""

    found = adapter(ref.provider)
    if found is None:
        return f"{ref.label}（{ref.provider}）还不认识，只能先把目录放进 OpenList 的挂载里"
    return found.reason


def direct_reason(provider: str) -> str:
    """这家的直连为什么开不了；能开时返回空串。"""

    found = adapter(provider)
    if found is None:
        return "这家的直连还没接"
    if found.direct_off:
        return f"{found.label}不能选「本项目」：{found.direct_off}"
    if found.direct:
        return ""
    tail = f"（要 {found.needs}）" if found.needs else ""
    return f"{found.label}的直连还没写{tail}"


def probe_label(provider: str) -> str:
    """按钮只写「测试取直链」：用哪张凭据由那一行本身说，不再写进按钮。"""
    return "测试取直链" if has_direct_adapter(provider) else "测试取直链"
