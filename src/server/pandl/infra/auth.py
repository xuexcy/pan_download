"""站点访问码：口令哈希、会话 cookie 的签发与校验、失败次数限速。

这里只管"凭什么能进来"，不认识任务、网盘和 aria2。几条边界写在这里，免得以后忘：

- **口令不落盘**：`data/settings.json` 里只存 scrypt 的盐和摘要，页面读配置时也看不到它，
  所以"访问码"这一格和其它密钥不一样——它永远显示为空，留空就是"不改"。
- **会话靠签名，不靠服务端表**：cookie 里是 `到期时间戳.签名`，签名密钥存在配置里。
  好处是重启不用重登、也不用清理过期记录；代价是"立刻让某个会话失效"要靠换密钥。
  换访问码、关访问码都会换掉密钥，所以那两下会顺带把其它设备踢下线（同一台机器保存完
  会拿到新 cookie，不会把自己踢出去）。
- **失败会限速**：同一个来源连续错 5 次锁 60 秒，锁的只是登录接口，不影响已登录的会话。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

COOKIE_NAME = "pandl_key"
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}  # 约 40ms 一次，够挡在线爆破
_MAX_FAILS = 5
_FAIL_WINDOW = 600.0
_LOCK_SECONDS = 60.0


def hash_code(code: str) -> str:
    """把口令变成能落盘的字符串：`scrypt$盐$摘要`。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(code.encode("utf-8"), salt=salt, **_SCRYPT)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_code(code: str, stored: str) -> bool:
    """按存下来的哈希校验口令；格式坏了就当校验失败，不抛异常。"""
    if not code or not stored:
        return False
    try:
        algo, salt_hex, digest_hex = stored.split("$")
        if algo != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False
    try:
        digest = hashlib.scrypt(code.encode("utf-8"), salt=salt, **_SCRYPT)
    except ValueError:  # 盐太短之类
        return False
    return hmac.compare_digest(digest, expected)


def new_secret() -> str:
    """签发 cookie 用的密钥；只存在配置里，换访问码时重掷一个。"""
    return secrets.token_hex(32)


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def issue(secret: str, days: float) -> tuple[str, int]:
    """签发一张会话票：返回 (cookie 值, 到期时间戳)。值为 `到期时间戳.签名`。"""
    seconds = max(1.0, float(days) * 86400.0)
    expires = int(time.time() + seconds)
    payload = str(expires)
    return f"{payload}.{_sign(secret, payload)}", expires


def valid(secret: str, raw: str | None) -> bool:
    """校验 cookie 值：签名对得上、也没过期。密钥为空意味着"没开访问码"，一律放行。"""
    if not secret:  # 没配密钥 = 没开访问码；调用方本来也不会问，这里只防手滑
        return True
    if not raw:
        return False
    payload, _, signature = raw.partition(".")
    if not payload.isdigit() or not signature:
        return False
    if int(payload) <= time.time():
        return False
    return hmac.compare_digest(signature, _sign(secret, payload))


class Throttle:
    """登录接口的失败计数：同一来源连续错 5 次锁 60 秒。

    只放内存，进程重启就清空——访问码是给"把人挡在门外"用的，不是堡垒机，
    重启后多给几次机会比落一张状态表划算。
    """

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}

    def _prune(self, now: float) -> None:
        for who, hits in list(self._fails.items()):
            kept = [ts for ts in hits if now - ts < _FAIL_WINDOW]
            if kept:
                self._fails[who] = kept
            else:
                self._fails.pop(who, None)

    def blocked(self, who: str) -> float:
        """还要等多少秒；0 表示没被锁。"""
        now = time.time()
        self._prune(now)
        hits = self._fails.get(who) or []
        if len(hits) < _MAX_FAILS:
            return 0.0
        # 从最近几次里最早的一次算起，锁 _LOCK_SECONDS
        until = hits[-_MAX_FAILS] + _LOCK_SECONDS
        return max(0.0, until - now)

    def fail(self, who: str) -> None:
        self._fails.setdefault(who, []).append(time.time())

    def reset(self, who: str) -> None:
        self._fails.pop(who, None)
