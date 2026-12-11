"""网盘页多勾合成一个任务：`POST /api/jobs {"paths": [...]}`。

规则：一块盘一个任务（同一块盘的若干项合成一个），条目路径相对所选路径的公共父目录，
所以云端层级原样落盘；同一路径被重复选中按 rel_path 去重。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from pandl.api.openlist_api import OpenListClient
from pandl.infra.config import build_config
from pandl.web import app as server
from pandl.web import common as web_common
from pandl.web.jobs_routes import common_parent, rel_under

TREE = {
    "/": [("阿里云盘", True, 0), ("夸克", True, 0)],
    "/阿里云盘": [("剧集", True, 0), ("单集", True, 0)],
    "/阿里云盘/剧集": [("S01", True, 0), ("S02", True, 0)],
    "/阿里云盘/剧集/S01": [("E01.mkv", False, 100)],
    "/阿里云盘/剧集/S02": [("E02.mkv", False, 200)],
    "/阿里云盘/单集": [("a.mkv", False, 300), ("b.mkv", False, 400)],
    "/夸克": [("电影", True, 0)],
    "/夸克/电影": [("c.mkv", False, 500)],
}


def nodes(path):
    return TREE.get("/" + path.strip("/") if path.strip("/") else "/", [])


class FakeOpenList(OpenListClient):
    """只实现 list_dir/stat，walk 用真实现（要测的正是它的 rel_path 拼接）。"""

    def __init__(self, *args, **kwargs):
        self.walked: list[str] = []

    async def list_dir(self, path, *, refresh=False):
        return [{"name": n, "is_dir": d, "size": s} for n, d, s in nodes(path)]

    async def stat(self, path):
        clean = "/" + path.strip("/")
        parent, name = clean.rsplit("/", 1)
        for n, d, s in nodes(parent):
            if n == name:
                return {"name": n, "is_dir": d, "size": s, "modified": ""}
        raise AssertionError(f"不存在的路径 {path}")

    async def walk(self, mount, subpath="", *, recursive=True, max_files=5000):
        self.walked.append(f"{mount}/{subpath}")
        return await super().walk(mount, subpath, recursive=recursive, max_files=max_files)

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


RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-x"},
    "pool": {"db_path": "{db}"},
    "aria2": {"default": "NAS", "profiles": {"NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "dest_dir": "/dl"}}},
    "drives": {
        "aliyun": {"mount": "/阿里云盘"},
        "quark": {"mount": "/夸克"},
    },
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("PAN_DL_CONFIG", str(path))
    monkeypatch.setenv("PAN_DL_SETTINGS", str(tmp_path / "conf" / "settings.json"))
    monkeypatch.setattr(web_common, "OpenListClient", FakeOpenList)
    monkeypatch.setattr(web_common, "Aria2Client", FakeAria2)
    app = server.create_app(build_config(raw))
    with TestClient(app) as test_client:
        yield test_client


def jobs_of(client):
    return client.get("/api/overview").json()["jobs"]


def entries_of(job):
    return [(e["rel_path"], e["size"]) for e in job["entries"]]


@pytest.mark.parametrize("subs,parent", [
    ([], ""),
    (["剧集/S01"], "剧集"),
    (["剧集/S01", "剧集/S02"], "剧集"),
    (["剧集/S01", "单集"], ""),
    (["剧集/S01/E01.mkv", "剧集/S02/E02.mkv"], "剧集"),
    (["剧集", "剧集/S01"], ""),
    (["剧集", "剧集"], ""),
])
def test_common_parent(subs, parent):
    assert common_parent(subs) == parent


def test_rel_under():
    assert rel_under("剧集", "剧集/S01") == "S01"
    assert rel_under("", "剧集/S01") == "剧集/S01"


def test_three_dirs_on_one_drive_become_one_job(client):
    resp = client.post("/api/jobs", json={"paths": [
        "/阿里云盘/剧集/S01", "/阿里云盘/剧集/S02", "/阿里云盘/单集",
    ]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 1 and len(body["jobs"]) == 1
    assert body["files"] == 4 and body["bytes"] == 1000

    jobs = jobs_of(client)
    assert len(jobs) == 1
    job = jobs[0]
    assert job["drive"] == "aliyun"
    assert job["subpath"] == ""            # 三项的公共父目录就是挂载根
    assert job["name"] == "aliyun 根目录 等 3 项"
    assert entries_of(job) == [
        ("剧集/S01/E01.mkv", 100),
        ("剧集/S02/E02.mkv", 200),
        ("单集/a.mkv", 300),
        ("单集/b.mkv", 400),
    ]
    assert job["dest"].endswith("/aliyun 根目录 等 3 项")   # 落盘就是任务名这一层


def test_two_dirs_under_same_parent_keep_cloud_layout(client):
    resp = client.post("/api/jobs", json={"paths": ["/阿里云盘/剧集/S01", "/阿里云盘/剧集/S02"]})
    assert resp.status_code == 200, resp.text
    job = jobs_of(client)[0]
    assert job["subpath"] == "剧集"
    assert job["name"] == "aliyun 剧集 等 2 项"
    assert entries_of(job) == [("S01/E01.mkv", 100), ("S02/E02.mkv", 200)]
    assert job["dest"].endswith("/aliyun 剧集 等 2 项")


def test_file_picked_together_with_its_dir_is_deduped(client):
    resp = client.post("/api/jobs", json={"paths": [
        "/阿里云盘/剧集/S01", "/阿里云盘/剧集/S01/E01.mkv",
    ]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["files"] == 1
    job = jobs_of(client)[0]
    assert job["subpath"] == "剧集"
    assert entries_of(job) == [("S01/E01.mkv", 100)]


def test_single_pick_still_one_item_path(client):
    resp = client.post("/api/jobs", json={"paths": ["/阿里云盘/剧集/S01"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["count"] == 1
    job = jobs_of(client)[0]
    assert job["subpath"] == "剧集/S01"     # 单勾沿用原来的单项目分支
    assert entries_of(job) == [("E01.mkv", 100)]


def test_cross_drive_picks_make_one_job_per_drive(client):
    resp = client.post("/api/jobs", json={"paths": ["/阿里云盘/单集", "/夸克/电影"], "name": "不该用这个名字"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 2
    assert body["files"] == 3 and body["bytes"] == 1200
    assert {j["drive"] for j in body["jobs"]} == {"aliyun", "quark"}
    names = {j["name"] for j in jobs_of(client)}
    assert names == {"aliyun 单集", "quark 电影"}   # 多个任务时不套用 body 里的名字


def test_pick_outside_mounts_is_refused(client):
    resp = client.post("/api/jobs", json={"paths": ["/阿里云盘/单集", "/不存在的盘/x"]})
    assert resp.status_code == 400
    assert "不在任何网盘挂载下" in resp.json()["detail"]
    assert jobs_of(client) == []


def test_delete_after_cloud_reaches_merged_job(client):
    resp = client.post("/api/jobs", json={
        "paths": ["/阿里云盘/剧集/S01", "/阿里云盘/剧集/S02"], "delete_after": "cloud",
    })
    assert resp.status_code == 200, resp.text
    assert jobs_of(client)[0]["delete_after"] == "cloud"


def test_name_from_body_is_used_for_single_drive(client):
    resp = client.post("/api/jobs", json={"paths": ["/阿里云盘/剧集/S01", "/阿里云盘/单集"], "name": "整季"})
    assert resp.status_code == 200, resp.text
    assert jobs_of(client)[0]["name"] == "整季"


def test_merged_job_event_says_how_many_items(client):
    client.post("/api/jobs", json={"paths": ["/阿里云盘/剧集/S01", "/阿里云盘/剧集/S02"]})
    events = client.get("/api/events").json()["events"]
    text = " ".join(e["message"] for e in events)
    assert "合并 2 项" in text and "2 个文件" in text
