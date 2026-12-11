from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import string
import time
from typing import Any
from urllib.parse import quote

import httpx

from ..infra.aes import cbc_decrypt, cbc_encrypt, ecb_decrypt

PUBLIC_KEY_URL = "https://yun.139.com/orchestration/auth-rebuild/key/v1.0/getRsaPublicKey"
LOGIN_URL = "https://user-njs.yun.139.com/user/thirdlogin"
REFRESH_URL = "https://aas.caiyun.feixin.10086.cn/tellin/authTokenRefresh.do"
QR_PAGE = "https://yun.139.com/w/#/qrcLogin"
AUTH_KEY = b"UqEZkrjCKfa02pP6jntzFmkzOz86zHUC"
DATA_KEY = b"qPqDw263XgFgL3u8"
LOGIN_VERSION = "7.18.1"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
CLIENT_CODE = "10701"
CLIENT_VERSION = "7.14.0"
CHANNEL = "1000101"
CHANNEL_SOURCE = "10000034"

CODE_WAITING = "200059541"
CODE_SCANNED = "200059548"
CODE_EXPIRED = "200059542"
CODE_CANCELLED = "200059549"

ALPHABET = string.ascii_letters + string.digits


class YiyunLoginError(RuntimeError):
    def __init__(self, message: str, code: str = "", status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status


def rand_text(length: int = 16) -> str:
    return "".join(random.choice(ALPHABET) for _ in range(length))


def device_id() -> str:
    return os.urandom(16).hex()


def local_ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def calc_sign(body: str, ts: str, rand: str) -> str:
    joined = "".join(sorted(quote(body, safe="")))
    body_md5 = hashlib.md5(base64.b64encode(joined.encode("utf-8"))).hexdigest()
    tail_md5 = hashlib.md5(f"{ts}:{rand}".encode("utf-8")).hexdigest()
    return hashlib.md5((body_md5 + tail_md5).encode("utf-8")).hexdigest().upper()


def base_headers() -> dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "User-Agent": BROWSER_UA,
        "mcloud-channel": CHANNEL,
        "mcloud-client": CLIENT_CODE,
        "mcloud-version": LOGIN_VERSION,
        "Origin": "https://yun.139.com",
        "Referer": "https://yun.139.com/",
        "x-DeviceInfo": f"||9|{CLIENT_VERSION}|chrome|120.0.0.0|||windows 10||zh-CN|||",
        "x-huawei-channelSrc": CHANNEL_SOURCE,
        "x-inner-ntwk": "2",
        "x-m4c-caller": "PC",
        "x-m4c-src": "10002",
        "Inner-Hcy-Router-Https": "1",
    }


def signed_headers(body: str, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    ts = local_ts()
    rand = rand_text(16)
    headers = base_headers()
    headers["mcloud-sign"] = f"{ts},{rand},{calc_sign(body, ts, rand)}"
    headers["x-SvcType"] = "1"
    if extra:
        headers.update(extra)
    return headers


def _der_tlv(data: bytes, offset: int) -> tuple[int, int, int]:
    tag = data[offset]
    length = data[offset + 1]
    offset += 2
    if length & 0x80:
        size = length & 0x7F
        length = int.from_bytes(data[offset:offset + size], "big")
        offset += size
    return tag, offset, length


def _der_walk(data: bytes, offset: int, end: int, integers: list[int]) -> None:
    while offset < end - 1:
        tag, start, length = _der_tlv(data, offset)
        stop = start + length
        if stop > end:
            break
        if tag == 0x02:
            integers.append(int.from_bytes(data[start:stop], "big"))
        elif tag == 0x30:
            _der_walk(data, start, stop, integers)
        elif tag == 0x03:
            _der_walk(data, start + 1, stop, integers)
        offset = stop


def parse_public_key(public_key: str) -> tuple[int, int]:
    text = "".join(ch for ch in str(public_key) if ch not in "\r\n\t ")
    if "-----" in text:
        parts = [chunk for chunk in text.split("-----") if chunk and "KEY" not in chunk.upper()]
        text = "".join(parts)
    try:
        raw = base64.b64decode(text)
    except Exception as exc:
        raise YiyunLoginError(f"公钥不是合法的 base64：{exc}") from exc
    integers: list[int] = []
    _der_walk(raw, 0, len(raw), integers)
    if len(integers) < 2:
        raise YiyunLoginError("公钥里找不到 RSA 参数")
    modulus, exponent = integers[0], integers[1]
    if modulus < 10:
        modulus, exponent = integers[1], integers[0]
    if modulus < 2 or exponent < 3:
        raise YiyunLoginError("公钥参数不合法")
    return modulus, exponent


def rsa_encrypt(message: bytes, modulus: int, exponent: int) -> bytes:
    size = (modulus.bit_length() + 7) // 8
    if len(message) > size - 11:
        raise YiyunLoginError("要加密的内容太长")
    padding = bytearray()
    while len(padding) < size - len(message) - 3:
        byte = os.urandom(1)[0]
        if byte:
            padding.append(byte)
    block = b"\x00\x02" + bytes(padding) + b"\x00" + message
    return pow(int.from_bytes(block, "big"), exponent, modulus).to_bytes(size, "big")


def envelope(plain: str) -> str:
    iv = os.urandom(16)
    sealed = cbc_encrypt(AUTH_KEY, iv, plain.encode("utf-8"))
    return base64.b64encode(iv + sealed).decode("ascii")


def unwrap(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise YiyunLoginError("登录接口没有返回内容")
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        raw = base64.b64decode(text)
    except Exception as exc:
        raise YiyunLoginError(f"登录接口返回了看不懂的内容：{text[:120]}") from exc
    if len(raw) < 32:
        raise YiyunLoginError(f"登录接口返回了看不懂的内容：{text[:120]}")
    try:
        plain = cbc_decrypt(AUTH_KEY, raw[:16], raw[16:])
    except ValueError as exc:
        raise YiyunLoginError(f"登录接口返回的密文解不开：{exc}") from exc
    return json.loads(plain.decode("utf-8"))


def parse_ticket(data: Any) -> dict[str, str]:
    text = str(data or "").strip()
    if not text:
        return {}
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        return {}
    try:
        plain = ecb_decrypt(DATA_KEY, raw)
    except ValueError:
        return {}
    try:
        payload = json.loads(plain.decode("utf-8"))
    except ValueError:
        return {}
    account = str(payload.get("account") or payload.get("simplifyAccount") or "")
    token = str(payload.get("token") or payload.get("authToken") or "")
    if not account or not token:
        return {}
    return {"account": account, "token": token}


def qr_content(sid: str, device: str) -> str:
    return f"{QR_PAGE}?sID={sid}&dID={device}&cType=9"


def login_plain(sid: str) -> str:
    secinfo = hashlib.sha1(f"fetion.com.cn:{sid}".encode("utf-8")).hexdigest().upper()
    payload = {
        "msisdn": "",
        "random": "",
        "dycpwd": sid,
        "cpid": 292,
        "clienttype": 670,
        "version": "mCloud_4.3.0_536",
        "pintype": 21,
        "secinfo": secinfo,
        "loginMode": "0",
        "extInfo": {},
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def login_headers(plain: str, skey: str, device: str) -> dict[str, str]:
    info = f"||9|{LOGIN_VERSION}|edge||{device}||macos 10.15.7||zh-CN|||"
    client_info = f"||9|{LOGIN_VERSION}|edge||{device}||macos 10.15.7||zh-CN|||ZWRnZQ=="
    extra = {
        "Caller": "web",
        "CMS-DEVICE": "default",
        "mcloud-route": "001",
        "x-DeviceInfo": info,
        "x-yun-client-info": client_info,
        "hcy-cool-flag": "1",
        "x-yun-api-version": "v1",
        "x-yun-app-channel": CHANNEL_SOURCE,
        "x-yun-channel-source": CHANNEL_SOURCE,
        "x-yun-module-type": "100",
        "x-yun-svc-type": "1",
        "mcloud-skey": skey,
    }
    return signed_headers(plain, extra=extra)


async def fetch_public_key(client: httpx.AsyncClient) -> str:
    body = json.dumps({"clientCode": CLIENT_CODE, "type": 1}, separators=(",", ":"))
    headers = signed_headers(
        body,
        extra={
            "mcloud-version": CLIENT_VERSION,
            "x-DeviceInfo": f"||9|{CLIENT_VERSION}|chrome|120.0.0.0|||windows 10||zh-CN|||",
        },
    )
    try:
        response = await client.post(PUBLIC_KEY_URL, content=body, headers=headers)
    except httpx.HTTPError as exc:
        raise YiyunLoginError(f"连不上移动云盘的取公钥接口：{exc}") from exc
    if response.status_code >= 400:
        raise YiyunLoginError(f"取公钥失败：HTTP {response.status_code}", status=response.status_code)
    try:
        payload = response.json()
    except ValueError as exc:
        raise YiyunLoginError("取公钥接口返回的不是 JSON") from exc

    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("publicKey", "public_key", "pubKey") and isinstance(value, str) and len(value) > 64:
                    found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    if not found:
        raise YiyunLoginError("取公钥接口没返回公钥")
    return found[0]


class QrTicket:
    def __init__(self, sid: str, device: str, skey: str, modulus: int, exponent: int):
        self.sid = sid
        self.device = device
        self.skey = skey
        self.modulus = modulus
        self.exponent = exponent
        self.created_at = time.time()

    @property
    def content(self) -> str:
        return qr_content(self.sid, self.device)

    def handle(self) -> str:
        raw = json.dumps({"sid": self.sid, "deviceID": self.device, "skey": self.skey})
        return base64.b64encode(raw.encode("utf-8")).decode("ascii")

    @classmethod
    def from_handle(cls, text: str) -> "QrTicket | None":
        try:
            payload = json.loads(base64.b64decode(text.encode("ascii")).decode("utf-8"))
        except Exception:
            return None
        sid = str(payload.get("sid") or "")
        device = str(payload.get("deviceID") or "")
        skey = str(payload.get("skey") or "")
        if not sid or not device or not skey:
            return None
        return cls(sid, device, skey, 0, 0)


async def start_qr(client: httpx.AsyncClient) -> QrTicket:
    public_key = await fetch_public_key(client)
    modulus, exponent = parse_public_key(public_key)
    sid = rand_text(16)
    device = device_id()
    skey = base64.b64encode(rsa_encrypt(AUTH_KEY, modulus, exponent)).decode("ascii")
    return QrTicket(sid, device, skey, modulus, exponent)


async def poll_qr(client: httpx.AsyncClient, ticket: QrTicket) -> tuple[str, dict[str, Any]]:
    plain = login_plain(ticket.sid)
    body = envelope(plain)
    headers = login_headers(plain, ticket.skey, ticket.device)
    try:
        response = await client.post(LOGIN_URL, content=body, headers=headers, timeout=20.0)
    except httpx.HTTPError as exc:
        raise YiyunLoginError(f"连不上移动云盘的扫码接口：{exc}") from exc
    if response.status_code >= 400:
        raise YiyunLoginError(f"扫码接口报错：HTTP {response.status_code}", status=response.status_code)
    payload = unwrap(response.text)
    code = str(payload.get("code") or "")
    if payload.get("success") or code == "0000":
        return "confirmed", payload
    if code == CODE_WAITING:
        return "waiting", payload
    if code == CODE_SCANNED:
        return "scanned", payload
    if code == CODE_EXPIRED:
        return "expired", payload
    if code == CODE_CANCELLED:
        return "cancelled", payload
    message = str(payload.get("desc") or payload.get("message") or code or "未知错误")
    raise YiyunLoginError(f"二维码登录失败：{message}", code=code)


def parse_login(payload: dict[str, Any]) -> dict[str, str]:
    data = payload.get("data")
    ticket = parse_ticket(data)
    account = ticket.get("account", "")
    token = ticket.get("token", "")
    if not account and isinstance(data, dict):
        account = str(data.get("account") or data.get("simplifyAccount") or "")
        token = str(data.get("token") or data.get("authToken") or "")
    if not account or not token:
        raise YiyunLoginError("扫码成功但没拿到账号或令牌")
    authorization = base64.b64encode(f"pc:{account}:{token}".encode("utf-8")).decode("ascii")
    return {"account": account, "access_token": token, "authorization": authorization}


async def refresh_authorization(
    account: str,
    access_token: str,
    *,
    timeout: float = 20.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    body = (
        "<root><token>" + access_token + "</token><account>" + account
        + "</account><clienttype>656</clienttype></root>"
    )
    headers = {
        "Content-Type": "application/xml;charset=UTF-8",
        "Referer": "https://yun.139.com/",
        "User-Agent": BROWSER_UA,
    }
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        try:
            response = await client.post(REFRESH_URL, content=body.encode("utf-8"), headers=headers)
        except httpx.HTTPError as exc:
            raise YiyunLoginError(f"连不上移动云盘的续期接口：{exc}") from exc
    text = response.text or ""
    if "<return>0</return>" not in text:
        raise YiyunLoginError("移动云盘不认这个令牌（续期被拒），请重新扫码")
    start = text.find("<accessToken>")
    end = text.find("</accessToken>")
    next_token = text[start + 13:end] if start >= 0 and end > start else ""
    if not next_token:
        raise YiyunLoginError("续期成功但没拿到新令牌")
    return base64.b64encode(f"pc:{account}:{next_token}".encode("utf-8")).decode("ascii")
