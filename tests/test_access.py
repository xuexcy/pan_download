"""站点访问码：口令哈希、会话 cookie、失败限速，以及把没票的人挡在门外的中间件。"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from pandl.infra import auth, settings
from pandl.infra.config import ConfigError, build_config

RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-verysecretvalue", "timeout": 20},
    "pool": {"poll_interval": 5, "max_attempts": 3, "retry_backoff": 30},
    "aria2": {
        "default": "NAS",
        "profiles": {"NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "secret": "xuearia2", "dest_dir": "/dl"}},
    },
    "drives": {"aliyun": {"mount": "/阿里云盘"}, "quark": {"mount": "/夸克"}},
}

CODE = "hunter2"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """一份临时 pool.yaml + 临时覆盖层，避免碰到仓库里的真配置和真数据库。"""
    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("PAN_DL_CONFIG", str(path))
    monkeypatch.setenv("PAN_DL_SETTINGS", str(tmp_path / "conf" / "settings.json"))
    return raw


def _opened(raw):
    """把访问码开起来：key 就是口令，等于"用户已经在设置页存过一次"。"""
    raw = json.loads(json.dumps(raw))
    raw["access"] = {"code_hash": auth.hash_code(CODE), "secret": auth.new_secret(), "session_days": 7}
    return build_config(raw)


# ---- 哈希与票 ---------------------------------------------------------


def test_hash_is_salted_and_verifies():
    stored = auth.hash_code(CODE)
    assert stored.startswith("scrypt$") and stored.count("$") == 2
    assert CODE not in stored
    assert auth.hash_code(CODE) != stored  # 每次新盐
    assert auth.verify_code(CODE, stored)
    assert not auth.verify_code("hunter3", stored)
    assert not auth.verify_code(CODE, "")
    assert not auth.verify_code(CODE, "scrypt$nothex$alsonothex")


def test_session_cookie_round_trip_and_forgery():
    secret = auth.new_secret()
    value, expires = auth.issue(secret, 7)
    assert expires > time.time()
    assert auth.valid(secret, value)
    # 密钥为空 = 没开访问码：谁来都放行（否则中间件一升级就把没开门的站锁死）
    assert auth.valid("", "")
    assert auth.valid("", value)
    # 有密钥但没有票：不放行
    assert not auth.valid(secret, "")
    # 换了密钥（= 换过访问码）旧票立刻作废，不用等服务端清理
    assert not auth.valid(auth.new_secret(), value)
    assert not auth.valid(secret, value + "0")
    payload = str(int(time.time()) - 5)
    assert not auth.valid(secret, f"{payload}.{auth._sign(secret, payload)}")


def test_throttle_locks_only_that_source():
    gate = auth.Throttle()
    assert gate.blocked("1.1.1.1") == 0
    for _ in range(auth._MAX_FAILS):
        gate.fail("1.1.1.1")
    assert gate.blocked("1.1.1.1") > 0
    assert gate.blocked("2.2.2.2") == 0
    gate.reset("1.1.1.1")
    assert gate.blocked("1.1.1.1") == 0


# ---- 配置层 -----------------------------------------------------------


def test_normalize_hashes_code_and_rotates_secret(env):
    cfg = build_config(json.loads(json.dumps(env)))
    patch = settings.normalize({"access": {"code": CODE, "session_days": 30}}, cfg)
    assert patch["access"]["code_hash"].startswith("scrypt$")
    assert CODE not in json.dumps(patch)
    assert patch["access"]["session_days"] == 30
    secret = patch["access"]["secret"]
    assert len(secret) == 64

    after = build_config(settings.candidate_raw(patch))
    assert after.access_code_hash == patch["access"]["code_hash"]
    view = settings.view(after)
    assert view["access"] == {"enabled": True, "session_days": 30}
    assert secret not in json.dumps(view)

    # 只调天数、码留空：哈希原样留着，密钥不重掷（否则每存一次设置就把自己踢下线）
    again = settings.normalize({"access": {"code": "", "session_days": 3}}, after)
    assert "code_hash" not in again["access"] and "secret" not in again["access"]


def test_normalize_clear_and_rejections(env):
    plain = build_config(json.loads(json.dumps(env)))
    with pytest.raises(ConfigError, match="至少 4"):
        settings.normalize({"access": {"code": "abc"}}, plain)
    with pytest.raises(ConfigError, match="最多 64"):
        settings.normalize({"access": {"code": "x" * 65}}, plain)
    with pytest.raises(ConfigError, match="365"):
        settings.normalize({"access": {"session_days": 366}}, plain)
    with pytest.raises(ConfigError, match="没开访问码"):
        settings.normalize({"access": {"clear": True}}, plain)

    opened = _opened(env)
    with pytest.raises(ConfigError, match="两件事别一起做"):
        settings.normalize({"access": {"code": CODE, "clear": True}}, opened)
    cleared = settings.normalize({"access": {"clear": True}}, opened)
    assert cleared["access"]["code_hash"] is None and cleared["access"]["secret"] is None
    assert settings.view(build_config(settings.candidate_raw(cleared)))["access"]["enabled"] is False


# ---- 接口层 -----------------------------------------------------------


def test_gate_blocks_pages_and_apis(env):
    from pandl.server import create_app

    with TestClient(create_app(_opened(env))) as client:
        # 页面：302 去登录页，并且记住原来要去哪
        res = client.get("/settings?x=1", follow_redirects=False)
        assert res.status_code == 302
        assert res.headers["location"] == "/login?next=/settings%3Fx%3D1"

        # 接口：401 JSON，页面脚本靠它跳登录页
        api = client.get("/api/config")
        assert api.status_code == 401 and api.json()["auth_required"] is True

        # 门自己用的东西必须放行，否则登录页也打不开
        assert client.get("/login").status_code == 200
        assert client.get("/static/app.css").status_code == 200
        state = client.get("/api/auth/state").json()
        assert state == {"enabled": True, "authenticated": False, "session_days": 7}

        # 错码：401，连错 5 次后 429（限速只锁登录）
        assert client.post("/api/auth/login", json={"code": "nope"}).status_code == 401
        for _ in range(auth._MAX_FAILS - 1):
            client.post("/api/auth/login", json={"code": "nope"})
        locked = client.post("/api/auth/login", json={"code": "nope"})
        assert locked.status_code == 429 and "秒后再试" in locked.json()["detail"]

        # 正确的码仍然被锁着——这是限速的意义，别一输对就放行
        assert client.post("/api/auth/login", json={"code": CODE}).status_code == 429


def test_login_then_everything_is_open(env):
    from pandl.server import create_app

    with TestClient(create_app(_opened(env))) as client:
        assert client.post("/api/auth/login", json={"code": CODE}).json()["ok"] is True
        assert auth.COOKIE_NAME in client.cookies
        assert client.get("/api/config").status_code == 200
        assert client.get("/settings").status_code == 200
        assert client.get("/api/auth/state").json()["authenticated"] is True
        client.post("/api/auth/logout")
        assert client.get("/api/config").status_code == 401


def test_no_code_keeps_site_wide_open(env):
    from pandl.server import create_app

    with TestClient(create_app(build_config(json.loads(json.dumps(env))))) as client:
        assert client.get("/api/config").status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/login").status_code == 200
        assert client.get("/api/auth/state").json()["authenticated"] is True
        assert client.post("/api/auth/login", json={"code": "whatever"}).json()["enabled"] is False


def test_setting_code_through_api_keeps_this_browser_in(env, tmp_path):
    from pandl.server import create_app

    with TestClient(create_app(build_config(json.loads(json.dumps(env))))) as client:
        res = client.put("/api/config", json={"access": {"code": CODE, "session_days": 14}})
        assert res.status_code == 200
        body = res.json()
        assert body["config"]["access"] == {"enabled": True, "session_days": 14}
        events = client.get("/api/events?limit=1").json()["events"]
        assert "访问码已启用" in events[0]["message"]
        # 保存那一刻就发了一张票：同一个浏览器不用回头再输一遍
        assert auth.COOKIE_NAME in client.cookies
        assert client.get("/api/config").status_code == 200

        saved = json.loads((tmp_path / "conf" / "settings.json").read_text(encoding="utf-8"))
        assert saved["access"]["code_hash"].startswith("scrypt$")
        assert CODE not in json.dumps(saved)

        # 关掉访问码：站又敞开了，其它设备的票也随密钥一起作废
        assert client.put("/api/config", json={"access": {"clear": True}}).status_code == 200
        assert client.get("/api/config").json()["access"]["enabled"] is False


def test_verify_endpoint_three_states(env):
    from pandl.server import create_app

    with TestClient(create_app(_opened(env))) as client:
        # 测试按钮本身也要过门：先登进来，未登录时它只该拿到 401
        assert client.post("/api/auth/verify", json={"code": CODE}).status_code == 401
        client.post("/api/auth/login", json={"code": CODE})
        assert client.post("/api/auth/verify", json={"code": CODE}).json()["level"] == "green"
        assert client.post("/api/auth/verify", json={"code": "nope"}).json()["level"] == "red"
        assert client.post("/api/auth/verify", json={"code": ""}).json()["level"] == "yellow"

    with TestClient(create_app(build_config(json.loads(json.dumps(env))))) as client:
        assert client.post("/api/auth/verify", json={"code": CODE}).json()["level"] == "yellow"
