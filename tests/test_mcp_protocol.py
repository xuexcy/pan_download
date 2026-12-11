"""MCP 协议层：token 门、mount 路径、tools/list、以及设置页那盏灯。

用真的走一遍 JSON-RPC（initialize → tools/list → tools/call），因为这些坑都在「路由挂对没」
「lifespan 有没有进」「压错前缀没有」这些地方，直接调工具函数是测不出来的。
"""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from pandl.web.app import create_app
from pandl.web.mcp_server import _rpc_json

from test_share_quark import make_config

TOKEN = "tok-0123456789abcdef"


def build_app(tmp_path, *, token: str = TOKEN, access: str = ""):
    cfg = make_config(tmp_path)
    cfg.mcp_token = token
    cfg.poll_interval = 5
    if access:
        from pandl.infra import auth

        cfg.access_code_hash = auth.hash_code(access)
        cfg.access_secret = auth.new_secret()
    return create_app(cfg)


def rpc(client, method: str, params: dict | None = None, *, token: str = TOKEN, rid: int = 1):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
    return client.post("/mcp/", headers=headers, json=body)


def initialize(client, *, token: str = TOKEN):
    return rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1"},
        },
        token=token,
    )


def test_without_token_the_endpoint_is_not_mounted(tmp_path):

    app = build_app(tmp_path, token="")
    with TestClient(app) as client:
        # 没 token 就不挂 /mcp：连 401 都不该给，客户端会以为「这台机器没开这个功能」
        assert client.post("/mcp/", json={}).status_code == 404


def test_token_is_required_and_checked(tmp_path):

    app = build_app(tmp_path)
    with TestClient(app) as client:
        missing = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert missing.status_code == 401
        assert missing.json()["error"] == "invalid_token"
        assert missing.headers["www-authenticate"].startswith("Bearer")

        wrong = initialize(client, token="tok-wrong-but-long-enough")
        assert wrong.status_code == 401


def test_both_spellings_of_the_endpoint_work(tmp_path):
    """客户端常写 `/mcp`（不带尾巴斜杠）：不能回 307，很多客户端不跟 POST 重定向。"""

    app = build_app(tmp_path)
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        for path in ("/mcp", "/mcp/"):
            res = client.post(path, headers=headers, json=body, follow_redirects=False)
            assert res.status_code == 200, (path, res.status_code)


def test_initialize_then_list_tools(tmp_path):

    app = build_app(tmp_path)
    with TestClient(app) as client:
        first = initialize(client)
        assert first.status_code == 200
        payload = _rpc_json(first)
        assert payload["result"]["serverInfo"]["name"] == "pan-download"

        listed = _rpc_json(rpc(client, "tools/list", rid=2))
        names = {item["name"] for item in listed["result"]["tools"]}
        assert names == {
            "submit_download",
            "share_files",
            "job_status",
            "list_downloads",
            "job_failures",
            "job_log",
            "control_job",
        }
        # 每个工具都得有说明，agent 是靠这句说明决定用哪个的
        assert all(item.get("description") for item in listed["result"]["tools"])


def test_tool_errors_come_back_as_data_not_crashes(tmp_path):

    app = build_app(tmp_path)
    with TestClient(app) as client:
        initialize(client)
        called = rpc(
            client,
            "tools/call",
            {"name": "submit_download", "arguments": {}},
            rid=3,
        )
        assert called.status_code == 200
        out = _rpc_json(called)["result"]["structuredContent"]
        assert out["ok"] is False
        assert out["error_code"] == "source_required"


def test_access_code_does_not_block_mcp(tmp_path):
    """网页的访问码只挡人；agent 不带 cookie，不能被 302 送到登录页。"""

    app = build_app(tmp_path, access="1234")
    with TestClient(app) as client:
        # 页面确实被挡着
        assert client.get("/api/config").status_code == 401
        assert initialize(client).status_code == 200


def test_selftest_endpoint_reports_green_with_tools(tmp_path):

    app = build_app(tmp_path)
    with TestClient(app) as client:
        res = client.post("/api/mcp/test").json()
        assert res["level"] == "green" and res["ok"] is True
        assert len(res["tools"]) == 7
        # 时刻精确到秒，页面拿它显示「测试时间」
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", res["checked_at"])


def test_selftest_without_token_is_red_and_says_what_to_do(tmp_path):

    app = build_app(tmp_path, token="")
    with TestClient(app) as client:
        res = client.post("/api/mcp/test").json()
        assert res["level"] == "red"
        assert "token" in res["message"]


def test_selftest_turns_yellow_when_the_token_is_wrong(tmp_path, monkeypatch):
    """门是通的、但客户端拿的 token 不对 → 黄灯（不是红灯：服务本身没毛病）。"""

    from pandl.web import mcp_server

    def deny(gate, token, **kwargs):
        raise PermissionError("token 不对")

    monkeypatch.setattr(mcp_server, "probe", deny)
    app = build_app(tmp_path)
    with TestClient(app) as client:
        res = client.post("/api/mcp/test").json()
        assert res["level"] == "yellow"
        assert res["ok"] is False
        assert "token" in res["message"]
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", res["checked_at"])


def test_config_exposes_mcp_section_with_masked_token(tmp_path):

    app = build_app(tmp_path, token="tok-0123456789abcdef")
    with TestClient(app) as client:
        cfg = client.get("/api/config").json()
        assert cfg["mcp"]["has_token"] is True
        assert cfg["mcp"]["token"] == "tok-01…cdef"
        assert cfg["mcp"]["max_jobs"] == 50


def test_setting_a_token_over_http_takes_effect_without_restart(tmp_path):

    app = build_app(tmp_path, token="")
    with TestClient(app) as client:
        body = {"mcp": {"token": "a-brand-new-token-123456", "max_jobs": 7}}
        saved = client.put("/api/config", json=body)
        assert saved.status_code == 200, saved.text
        assert client.post("/api/config", json={}).status_code in (200, 405)

        # 同一个进程里：新 token 立刻能用，/mcp 也挂上了
        assert initialize(client, token="a-brand-new-token-123456").status_code == 200
        assert client.get("/api/config").json()["mcp"]["max_jobs"] == 7


def test_short_token_is_rejected(tmp_path):

    app = build_app(tmp_path, token="")
    with TestClient(app) as client:
        res = client.put("/api/config", json={"mcp": {"token": "short"}})
        assert res.status_code == 400
        assert "16" in res.json()["detail"]


def test_token_can_be_generated_and_cleared(tmp_path):

    app = build_app(tmp_path, token=TOKEN)
    with TestClient(app) as client:
        made = client.post("/api/mcp/token").json()
        assert len(made["token"]) >= 32 and made["saved"] is False

        # 回传掩码 = 不改
        mask = client.get("/api/config").json()["mcp"]["token"]
        client.put("/api/config", json={"mcp": {"token": mask}})
        assert initialize(client).status_code == 200

        client.put("/api/config", json={"mcp": {"clear": True}})
        assert client.post("/mcp/", json={}).status_code == 404
