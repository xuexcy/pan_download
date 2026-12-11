"""撞上单个任务上限（5000 个文件）时，页面要弹框，而不是一句会自己消失的 toast。

真实场景：一次勾了整个网盘目录，`walk` 只登记前 5000 个，其余静默丢掉。用户会以为
"选中的都排上了"，过几天才发现少了一大半。所以：

- 后端：`truncated` 之外还要给出 `limit`，别让网页自己再写一遍 5000；
- 前端：`common.js` 提供一个"知道了"的弹框，两个建任务入口都在 truncated 时弹它。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pandl.api.openlist_api import OpenListClient, RemoteFile
from pandl.infra.config import build_config
from pandl.web import app as server
from pandl.web import common as web_common

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "web"
SERVER = ROOT / "src" / "server"


def test_common_js_has_a_notice_dialog():
    js = (WEB / "common.js").read_text(encoding="utf-8")
    assert "const notify = ({ title" in js
    assert 'box.id = "notify-dialog"' in js
    assert "showModal()" in js
    # 只关一次、关掉就 resolve，不然页面会卡在 await 上
    assert 'box.addEventListener("close"' in js


@pytest.mark.parametrize("page,needle", [
    ("drives.html", "res.truncated"),
    ("index.html", "result.truncated"),
])
def test_each_create_entry_pops_the_dialog_when_truncated(page, needle):
    html = (WEB / page).read_text(encoding="utf-8")
    at = html.index(needle)
    branch = html[at: at + 800]
    assert "notify({" in branch, f"{page} 的 truncated 分支没有弹框"
    assert "limit" in branch, f"{page} 应该用后端给的上限，而不是自己写死"


def test_routes_report_the_limit_with_truncation():
    src = (SERVER / "pandl" / "web" / "jobs_routes.py").read_text(encoding="utf-8")
    assert src.count('"limit": LIMIT') >= 1
    assert 'out["limit"] = LIMIT' in src


# ------------------------------------------------------------------ 接口层
RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-x"},
    "pool": {"db_path": "{db}"},
    "aria2": {"default": "NAS", "profiles": {"NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "dest_dir": "/dl"}}},
    "drives": {
        "aliyun": {"mount": "/阿里云盘"},
        "quark": {"mount": "/夸克"},
    },
}


class FullOpenList(OpenListClient):
    """每一层都是 5000 个文件：正好撞上单个任务上限。"""

    def __init__(self, *args, **kwargs):
        pass

    async def list_dir(self, path, *, refresh=False):
        return [{"name": "大目录", "is_dir": True, "size": 0}]

    async def stat(self, path):
        return {"name": "大目录", "is_dir": True, "size": 0, "modified": ""}

    async def walk(self, mount, subpath="", *, recursive=True, max_files=5000):
        return [
            RemoteFile(path=f"{mount}/{subpath}/f{i:04d}.mkv", rel_path=f"f{i:04d}.mkv", name=f"f{i:04d}.mkv", size=1)
            for i in range(max_files)
        ]

    async def mount_capacities(self):
        return {}

    async def storages(self):
        return []

    async def aclose(self):
        return None


class FakeAria2:
    def __init__(self, *args, **kwargs):
        pass

    async def aclose(self):
        return None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import json

    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("PAN_DL_CONFIG", str(path))
    monkeypatch.setenv("PAN_DL_SETTINGS", str(tmp_path / "conf" / "settings.json"))
    monkeypatch.setattr(web_common, "OpenListClient", FullOpenList)
    monkeypatch.setattr(web_common, "Aria2Client", FakeAria2)
    with TestClient(server.create_app(build_config(raw))) as test_client:
        yield test_client


def test_one_path_that_hits_the_limit_says_so_and_reports_the_limit(client):
    resp = client.post("/api/jobs", json={"path": "/阿里云盘/大目录"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["truncated"] is True
    assert body["files"] == 5000
    assert body["limit"] == 5000


def test_merged_picks_report_truncation_and_the_limit(client):
    resp = client.post("/api/jobs", json={"paths": ["/阿里云盘/大目录", "/夸克/大目录"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 2
    assert body["truncated"] is True
    assert body["limit"] == 5000
    assert all(j["truncated"] for j in body["jobs"])
