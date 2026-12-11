"""三步建任务：先登记，再定「下载链接提供方 / 是否转存 / 交给 aria2」，确认之后才允许勾文件。

这一步的意义是把「怎么下」和「下什么」分开：新建表单只填名字和来源，下载方式在任务页
选一次、保存后锁住；没保存之前，调度器不碰它，`pick` 也回 409。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pandl.api.openlist_api import OpenListClient, RemoteFile
from pandl.infra.config import build_config
from pandl.web import app as server
from pandl.web import common as web_common

ROOT = Path(__file__).resolve().parents[1]

RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-x"},
    "pool": {"db_path": "{db}"},
    "aria2": {"default": "NAS", "profiles": {"NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "dest_dir": "/dl"}}},
    "drives": {"aliyun": {"mount": "/阿里云盘"}},
}

TREE = [("S01E01.mkv", 100), ("S01E02.mkv", 200)]


class SmallOpenList(OpenListClient):
    def __init__(self, *args, **kwargs):
        pass

    async def list_dir(self, path, *, refresh=False):
        return [{"name": "剧集", "is_dir": True, "size": 0}]

    async def stat(self, path):
        return {"name": "剧集", "is_dir": True, "size": 0, "modified": ""}

    async def walk(self, mount, subpath="", *, recursive=True, max_files=5000):
        return [
            RemoteFile(path=f"{mount}/{subpath}/{rel}", rel_path=rel, name=rel.rsplit("/", 1)[-1], size=size)
            for rel, size in TREE
        ]

    async def mount_capacities(self):
        return {}

    async def storages(self):
        return []

    async def aclose(self):
        return None


class FakeAria2:
    submitted: list[dict] = []

    def __init__(self, *args, **kwargs):
        pass

    async def add_uri(self, url, *, dir="", out="", header=None, extra=None):
        FakeAria2.submitted.append({"url": url, "out": out})
        return f"g{len(FakeAria2.submitted)}"

    async def aclose(self):
        return None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    FakeAria2.submitted = []
    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("PAN_DL_CONFIG", str(path))
    monkeypatch.setenv("PAN_DL_SETTINGS", str(tmp_path / "conf" / "settings.json"))
    monkeypatch.setattr(web_common, "OpenListClient", SmallOpenList)
    monkeypatch.setattr(web_common, "Aria2Client", FakeAria2)
    with TestClient(server.create_app(build_config(raw))) as test_client:
        yield test_client


def make_draft(client, **extra):
    body = {"path": "/阿里云盘/剧集", "name": "剧集", "pick": True, "draft": True}
    body.update(extra)
    res = client.post("/api/jobs", json=body)
    assert res.status_code == 200, res.text
    return res.json()["job_id"]


def test_a_draft_waits_and_pick_is_refused(client):
    job_id = make_draft(client)
    job = client.get("/api/overview").json()["jobs"][0]
    assert job["id"] == job_id
    assert not job["facts"]["configured"]
    res = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E01.mkv"]})
    assert res.status_code == 409
    assert "保存" in res.json()["detail"]


def test_setup_view_offers_what_the_drive_supports(client):
    job_id = make_draft(client)
    view = client.get(f"/api/jobs/{job_id}/setup").json()
    assert view["share"] is False
    assert view["allowed"]["transfer"] == [False]
    assert view["default"]["link"] == "openlist"
    # 阿里云盘不开「本项目给链」：下拉里就只剩 OpenList 一项，前端据此把它封住
    assert view["allowed"]["link"] == ["openlist"]
    assert view["aria2"] == [{"name": "NAS", "dest_dir": "/dl"}]


def test_saving_setup_locks_it_and_releases_the_scheduler(client, tmp_path):
    job_id = make_draft(client)
    res = client.post(
        f"/api/jobs/{job_id}/setup",
        json={"link": "openlist", "transfer": False, "aria2": "NAS"},
    )
    assert res.status_code == 200, res.text
    job = client.get("/api/overview").json()["jobs"][0]
    assert job["facts"]["configured"]
    assert job["aria2_choice"] == "NAS"
    assert job["await_pick"] == 1

    picked = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E01.mkv"]})
    assert picked.status_code == 200, picked.text
    assert picked.json()["files"] == 1


def test_mounted_drive_cannot_ask_for_the_project_link(client):
    job_id = make_draft(client)
    res = client.post(
        f"/api/jobs/{job_id}/setup",
        json={"link": "project", "transfer": False, "aria2": ""},
    )
    assert res.status_code == 400
    assert "本项目" in res.json()["detail"]


def test_a_draft_never_reaches_aria2(client):
    make_draft(client)
    client.post("/api/tick")
    assert FakeAria2.submitted == []
    entries = client.get("/api/overview").json()["jobs"][0]["entries"]
    assert all(not entry["gid"] for entry in entries)


def test_setup_card_says_it_locks_and_shows_no_fake_choices():
    """任务详情那张卡片：标题写「保存后不可修改」，aria2 下拉里只有套件真名。

    以前标题是「还没定怎么下」，aria2 那一栏还挂着一个 value="" 的「默认套件」——
    选了它并不知道到底落到哪台机器；现在默认哪套就把那套选上。
    """

    html = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
    assert "保存后不可修改" in html
    assert "还没定怎么下" not in html
    assert ">默认套件</option>" not in html
    # 只有一个可选值就不给下拉（夸克的「是否转存」、阿里云的「下载链接提供方」）
    assert 'const locked = (list) => (list.length > 1 ? "" : " disabled");' in html
