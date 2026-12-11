"""用户可见的中文文案（后端运行时）。

跨文件重复出现的提示集中在这里，改名/改措辞时只改一处；带参数或前缀的
提示用函数生成，让拼接规则也只有一份。

前端的同类文案在 src/web/labels.js；两个运行时彼此独立，互不 import。
这里只收"用户看到的句子"，变量名与代码注释里的中文不在其列。
"""

# —— 直连能力 ----------------------------------------------------------
NO_DIRECT = "此网盘不支持直连"
FILL_QUARK_COOKIE = "先填夸克网页版的 Cookie（浏览器 F12 → Network → Cookie）"
FILL_ALIYUN_TOKEN = "先在网盘页 → 齿轮里扫码登录阿里云盘，拿到 refresh_token"
NO_ALIYUN_TOKEN = "没有可用的阿里云盘凭据：网盘页 → 齿轮 → 扫码登录一次"
FILL_TIANYI_TOKEN = "先在网盘页 → 齿轮里扫码登录天翼云盘，拿到会话"
NO_TIANYI_TOKEN = "没有可用的天翼云盘凭据：网盘页 → 齿轮 → 扫码登录一次"
FILL_YIYUN_TOKEN = "先在网盘页 → 齿轮里扫码登录移动云盘"
NO_YIYUN_TOKEN = "没有可用的移动云盘凭据：网盘页 → 齿轮 → 扫码登录一次"

# —— 取链 / 读分享的错误 ------------------------------------------------
def cant_connect_quark(exc: object) -> str:
    return f"连不上夸克：{exc}"


def quark_not_found(where: object) -> str:
    return f"夸克盘上找不到：{where}"


def tianyi_not_found(where: object) -> str:
    return f"天翼云盘上找不到：{where}"


def yiyun_not_found(where: object) -> str:
    return f"移动云盘上找不到：{where}"


def aliyun_not_found(where: object) -> str:
    return f"阿里云盘上找不到：{where}"


def cant_read_share(exc: object) -> str:
    return f"读不了这条分享：{exc}"


# —— 夸克扫码 ----------------------------------------------------------
def qr_apply_failed(reason: object) -> str:
    return f"申请二维码失败：{reason}"


QR_SESSION_GONE = "二维码会话不存在，请重新申请"
QR_NOT_CLAIMED = "二维码还没确认登录，或 Cookie 已被领取过"

# —— 填 Cookie 指引（网盘页 → 齿轮）-------------------------------------
# 这一句在多个后端提示里重复，抽成基底，改一次全部跟着变。
COOKIE_HINT = "网盘页 → 齿轮 → 填 Cookie"
TOKEN_HINT = "网盘页 → 齿轮 → 扫码登录阿里云盘（refresh_token）"
TIANYI_HINT = "网盘页 → 齿轮 → 扫码登录天翼云盘（会话）"
YIYUN_HINT = "网盘页 → 齿轮 → 扫码登录移动云盘"
NO_QUARK_ACCOUNT = f"还没有能动手的夸克账号：{COOKIE_HINT}"
NO_ALIYUN_ACCOUNT = f"还没有能动手的阿里云盘账号：{TOKEN_HINT}"
NO_TIANYI_ACCOUNT = f"还没有能动手的天翼云盘账号：{TIANYI_HINT}"
NO_YIYUN_ACCOUNT = f"还没有能动手的移动云盘账号：{YIYUN_HINT}"
SHARE_NEEDS_COOKIE = f"{COOKIE_HINT}（不用挂载也能处理分享）"
SHARE_SNAPSHOT_EMPTY = "这条任务建立时没记下分享清单：点「刷新清单」读一次（平时不会自己去看分享）"
NO_QUARK_COOKIE = "没有可用的夸克 Cookie：请到网盘页的齿轮里填一个（分享转存和直连都要用）"
COOKIE_EXPIRED = "Cookie 过期了：网盘页 → 齿轮 → 重新贴一次 Cookie"


def share_no_cookie(key: object) -> str:
    return (
        f"这个任务是夸克分享，但账号 {key} 没有可用的 Cookie（网盘页 → 齿轮 → Cookie）"
    )


def share_needs_credential(provider: object) -> str:
    """建分享任务但没有可用账号：按网盘说清楚该去填哪一样凭据。"""

    code = str(provider or "")
    if code == "aliyun":
        return f"{TOKEN_HINT}（不用挂载也能处理分享）"
    if code == "tianyi":
        return f"{TIANYI_HINT}（不用挂载也能处理分享）"
    if code == "mobile":
        return f"{YIYUN_HINT}（不用挂载也能处理分享）"
    return SHARE_NEEDS_COOKIE


def share_no_credential(provider: object, key: object) -> str:
    """跑分享任务时账号凭据不见了（删过、清空过）：别让它报成"夸克分享"。"""

    code = str(provider or "")
    if code == "aliyun":
        return f"这个任务是阿里云盘分享，但账号 {key} 没有可用的 refresh_token（{TOKEN_HINT}）"
    if code == "tianyi":
        return f"这个任务是天翼云盘分享，但账号 {key} 没有可用的登录会话（{TIANYI_HINT}）"
    if code == "mobile":
        return f"这个任务是移动云盘分享，但账号 {key} 没有可用的 authorization（{YIYUN_HINT}）"
    return share_no_cookie(key)


# —— 访问码 ------------------------------------------------------------
ACCESS_NOT_SET = "还没设置访问码，填一个再测"
ACCESS_EMPTY = "先在「访问码」那格填一个再测"
ACCESS_OK = "访问码正确"
ACCESS_BAD = "访问码不对"
