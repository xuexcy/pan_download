"""「重新读容量」按钮 + 容量换算口径——都是用户 2026-12-02 当场指出来的。

1. 点一下按钮弹「path is not defined」：处理器里引用了一个模块里根本不存在的变量
   `path`，要回到的其实是 `cur`（当前这一层）。
2. 显示出来的容量和 OpenList 网页对不上：后端按 1e9 除，OpenList 按 1024 除。
   天翼个人云 32212254720 字节，人家写「30 GB」，我们写「32.2 GB」；阿里 105 GiB
   写「112.7 GB」；飞牛 vol2 的 949 GiB 写成「1019.0 GB」。
   顺带把「先在后端化成 GB、再由前端拼字符串」整个去掉：那样会二次取整
   （74,448,896 字节 → 0.1 GB → 102 MB），现在后端只给字节，页面统一 fmtBytes(x, 2)。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pandl.api.openlist_api import DriveCapacity, OpenListClient
from pandl.infra.config import build_config
from pandl.web import app as server
from pandl.web import common as web_common

WEB = Path(__file__).resolve().parents[1] / "src" / "web"

RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-x"},
    "pool": {"db_path": "{db}"},
    "aria2": {"default": "NAS", "profiles": {"NAS": {"rpc_url": "", "dest_dir": "/dl"}}},
    "drives": {
        "aliyun": {"mount": "/阿里云盘"},
        "tianyi": {"mount": "/天翼个人云"},
    },
}


def test_refresh_button_comes_back_to_current_path_not_an_undefined_name():
    html = (WEB / "drives.html").read_text(encoding="utf-8")
    assert "openPath(path)" not in html, "这正是用户看到的「path is not defined」"
    start = html.index('document.getElementById("file-head").addEventListener("click"')
    handler = html[start:]
    handler = handler[: handler.index("\n});")]
    assert "openPath(cur)" in handler, "刷完要回到当前这一层，不是回到某个叫 path 的东西"
    assert 'btn.disabled = true' in handler, "读的过程中别能连点"
    assert 'toast("容量已重新读取", "ok")' in handler, "点完得有个说法，否则不知道刷没刷"


def test_capacity_cells_print_raw_bytes_like_the_openlist_page():
    """容量格跟 OpenList 一样：后端只交字节，前端 fmtBytes(bytes, 2) 排版（14 TiB 会自动变 TB）。"""
    html = (WEB / "drives.html").read_text(encoding="utf-8")
    assert "_gb" not in html and "fmtGb" not in html, "不要再走「先化成 GB 再拼字符串」那条路"
    assert 'fmtBytes(used, 2)' in html and 'fmtBytes(total, 2)' in html
    assert 'fmtBytes(r.free_bytes, 2)' in html


class FakeCapacityList(OpenListClient):
    """只说容量，不碰网络。数字是用户报的那两台盘的真实值。"""

    def __init__(self, *args, **kwargs):
        self.refreshed: bool | None = None

    async def mount_capacities(self, *, refresh=True):
        self.refreshed = refresh
        return {
            "/阿里云盘": DriveCapacity("/阿里云盘", 112742891520, 24280630663, 88462260857, known=True),
            "/天翼个人云": DriveCapacity("/天翼个人云", 32212254720, 3162596186, 29049658534, known=True),
        }

    async def mount_flags(self):
        return {}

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
    monkeypatch.setattr(web_common, "OpenListClient", FakeCapacityList)
    app = server.create_app(build_config(raw))
    with TestClient(app) as test_client:
        yield test_client


def test_drive_rows_report_raw_bytes_not_a_rounded_gb(client):
    """接口只交字节：排成「105 GB」是 112742891520 / 1024**3，不是 112.7。"""

    rows = {row["key"]: row for row in client.get("/api/drives").json()}
    assert rows["aliyun"]["total_bytes"] == 112742891520, "112742891520 / 1024**3 = 105 GiB"
    assert rows["aliyun"]["used_bytes"] == 24280630663
    assert rows["aliyun"]["free_bytes"] == 88462260857
    assert "total_gb" not in rows["aliyun"], "别再让后端先取整一遍"
    assert rows["tianyi"]["total_bytes"] == 32212254720, "OpenList 网页上写的是 30 GB（原来是 32.2）"
