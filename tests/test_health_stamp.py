"""连通性测试要带「检测时刻」（精确到秒）。

只给绿黄红等于没给状态：用户没法判断这个灯是三分钟前测的、还是昨天测完一直摆着。
所以每个"测一下"的接口都在结果里回 `checked_at`，页面照原样画出来；
时刻由后端生成（浏览器时钟可能不准），格式固定成 `YYYY-MM-DD HH:MM:SS`。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pandl.api.openlist_api import OpenListClient
from pandl.infra.config import build_config
from pandl.web import app as server
from pandl.web import common as web_common

WEB = Path(__file__).resolve().parents[1] / "src" / "web"
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-x"},
    "pool": {"db_path": "{db}"},
    "aria2": {"default": "NAS", "profiles": {"NAS": {"rpc_url": "", "dest_dir": "/dl"}}},
    "drives": {"quark": {"mount": "/夸克"}, "empty": {"mount": "/空盘"}, "ali": {"mount": "/阿里", "provider": "aliyun"}},
}


class NoFilesOpenList(OpenListClient):
    """盘是空的：取链那条路会在「没有样本文件」处停下，不碰网络。"""

    def __init__(self, *args, **kwargs):
        pass

    async def walk(self, mount, subpath="", *, recursive=True, max_files=5000):
        return []

    async def mount_capacities(self, *, refresh=True):
        return {}

    async def storages(self):
        return []

    async def aclose(self):
        return None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("PAN_DL_CONFIG", str(path))
    monkeypatch.setenv("PAN_DL_SETTINGS", str(tmp_path / "conf" / "settings.json"))
    monkeypatch.setattr(web_common, "OpenListClient", NoFilesOpenList)
    with TestClient(server.create_app(build_config(raw))) as test_client:
        yield test_client


def assert_stamped(body: dict) -> None:
    """只钉「有这个时刻、格式精确到秒」；有没有 level 是各接口自己的事。"""
    at = body.get("checked_at")
    assert isinstance(at, str) and STAMP.match(at), body


def test_health_openlist_carries_a_checked_at(client):
    # 地址留空会退回配置里的地址；这里连不上是正常的，重点是结果里带时刻
    body = client.post("/api/health/openlist", json={"base_url": ""}).json()
    assert body["level"] == "red"
    assert_stamped(body)


def test_health_aria2_covers_every_suite_with_stamps(client):
    body = client.get("/api/health/aria2s").json()
    assert body["default"] == "NAS"
    assert_stamped(body)
    assert body["items"] and all(STAMP.match(item["checked_at"]) for item in body["items"])


def test_verify_reports_when_it_ran(client):
    body = client.post("/api/auth/verify", json={"code": "0000"}).json()
    assert_stamped(body)


def test_openlist_probe_stamps_the_run(client):
    body = client.post("/api/drives/empty/probe").json()
    assert body["ok"] is False
    assert_stamped(body)


def test_direct_probe_stamps_the_run(client):
    body = client.post("/api/drives/quark/probe-direct", json={}).json()
    assert body["level"] == "red"          # 没配 Cookie，先在这句上停住
    assert_stamped(body)


def test_ui_prints_the_stamp_next_to_the_light():
    settings = (WEB / "settings.html").read_text(encoding="utf-8")
    # 四处测试：OpenList / 每个 aria2 套件 / 访问码 / MCP，各有一个 .stamp
    assert settings.count('<span class="stamp"></span>') == 4
    assert settings.count("healthTesting(root);") == 4
    assert 'root.querySelector(".msg").textContent = "测试中…"' not in settings

    common = (WEB / "common.js").read_text(encoding="utf-8")
    assert 'const healthTesting = (root) => {' in common
    # 优先用后端给的时刻，后端没给才退回本地时间
    assert "result?.checked_at || (result?.level ? healthStamp() : \"\")" in common
    # 界面上只写钟点，前面带「测试时间：」；日期只留在 title 里（后端仍然是完整的 YYYY-MM-DD HH:MM:SS）
    assert 'healthClock = (at) => String(at || "").replace(' in common
    assert 'stamp.innerHTML = at ? `测试时间：${clockHtml(at)}` : "";' in common
    assert 'stamp.title = at ? `测试时间：${at}` : "";' in common
    # 钟点套一层等宽字体：PingFang 的数字是比例宽度，tabular-nums 不生效，
    # 不套的话同一个灯换个时刻整块宽度就变（11:11:11 比 88:88:88 窄 20px）。
    assert 'const clockHtml = (at) => `<span class="clock">${esc(healthClock(at))}</span>`;' in common
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert '.clock { display: inline-block; width: 4.2em; text-align: left;' in css
    assert 'font-variant-numeric: tabular-nums; font-feature-settings: "tnum" 1;' in css
    # 内容长的页面（任务/设置/记录）有竖向滚动条，会吃掉 15px 可用宽度。
    # 现在滚动条只属于顶栏下面那一块：外壳是整屏高的 flex 列、滚的是 .main，
    # 顶栏横贯整个窗口，所以滚动条不会出现在顶栏右边，四页顶栏永远同宽。
    assert ".app { display: flex; flex-direction: column; height: 100vh; }" in css
    assert "scrollbar-gutter: stable;" in css           # 预留在 .main 上
    assert "html { scrollbar-gutter" not in css         # 不在整页上
    assert "flex: 0 0 auto; position: relative; z-index: 5; height: var(--topbar-h);" in css

    drives = (WEB / "drives.html").read_text(encoding="utf-8")
    assert '测试时间：<span class="clock">${esc(healthClock(res.checked_at))}</span>' in drives
    assert "测试时间：${esc(res.checked_at)}" in drives
    assert "检测时刻" not in drives


def test_stamp_has_seconds_not_just_minutes():
    """`time.strftime` 的格式里必须有 %S，否则「精确到秒」名不副实。"""
    # 时刻的格式只在 common.stamp() 里写一份，各家健康检查都走它
    common = (WEB.parent / "server" / "pandl" / "web" / "common.py").read_text(encoding="utf-8")
    assert '%Y-%m-%d %H:%M:%S' in common
    auth = (WEB.parent / "server" / "pandl" / "web" / "auth_routes.py").read_text(encoding="utf-8")
    assert '%Y-%m-%d %H:%M:%S' in auth
    drives_routes = (WEB.parent / "server" / "pandl" / "web" / "drives_routes.py").read_text(encoding="utf-8")
    assert '%Y-%m-%d %H:%M:%S' in drives_routes


def test_aliyun_can_still_probe_its_refresh_token(client):
    body = client.post("/api/drives/ali/probe-direct", json={}).json()
    assert body["level"] == "red"
    assert "refresh_token" in body["message"], body["message"]
    assert "没有本项目的取链接口" not in body["message"]
    assert_stamped(body)
