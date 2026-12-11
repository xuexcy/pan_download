"""记录页的事件接口：按级别/任务过滤、带任务名、计数对得上。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from pandl.web import app as server
from pandl.web import common as web_common  # create_app 与它用到的客户端都在这一层，打补丁要打在这里
from pandl.infra.config import build_config
from pandl.infra.db import Store

RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-x"},
    "pool": {"db_path": "{db}"},
    "aria2": {"default": "NAS", "profiles": {"NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "dest_dir": "/dl"}}},
    "drives": {"aliyun": {"mount": "/阿里云盘"}},
}


class FakeOpenList:

    async def storages(self):
        return []


    def __init__(self, *args, **kwargs):
        pass

    async def mount_capacities(self):
        return {}

    async def aclose(self):
        return None


class FakeAria2:
    def __init__(self, *args, **kwargs):
        pass

    async def aclose(self):
        return None


@pytest.fixture()
def store(tmp_path):
    db = Store(tmp_path / "pool.db")
    yield db
    db.close()


def test_list_events_filters_level_and_job(store):
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="S1", name="测试任务")
    store.event("info", "新建任务", job_id=job_id)
    store.event("warn", "重试 1/3", job_id=job_id)
    store.event("error", "失败：a.mkv", job_id=job_id)
    store.event("error", "tick 异常")                     # 不挂任务的系统事件

    assert len(store.list_events()) == 4
    assert [e["level"] for e in store.list_events(level="error")] == ["error", "error"]
    assert len(store.list_events(job_id=job_id)) == 3
    # 系统事件没有任务名，但也不能被 join 丢掉
    orphan = store.list_events(level="error", job_id="")[0]
    assert orphan["job_name"] == ""


def test_list_events_carries_job_name(store):
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="S1", name="我的任务")
    store.event("info", "任务已取消", job_id=job_id)
    assert store.list_events()[0]["job_name"] == "我的任务"


def test_event_counts_follow_job_filter(store):
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="S1", name="任务")
    store.event("info", "a", job_id=job_id)
    store.event("warn", "b", job_id=job_id)
    store.event("error", "c")
    assert store.event_counts() == {"info": 1, "warn": 1, "error": 1}
    assert store.event_counts(job_id=job_id) == {"info": 1, "warn": 1}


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
    with TestClient(server.create_app(build_config(raw))) as test_client:
        yield test_client


def test_events_api_filters_and_limits(client):
    store = client.app.state.pandl.store
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="S1", name="甲")
    store.event("info", "开始", job_id=job_id)
    store.event("error", "炸了", job_id=job_id)

    data = client.get("/api/events", params={"limit": 1}).json()
    assert data["limit"] == 1
    assert len(data["events"]) == 1
    assert data["events"][0]["message"] == "炸了"
    assert data["counts"] == {"info": 1, "error": 1}

    only_errors = client.get("/api/events", params={"level": "error"}).json()
    assert [e["message"] for e in only_errors["events"]] == ["炸了"]

    by_job = client.get("/api/events", params={"job_id": job_id}).json()
    assert len(by_job["events"]) == 2
    assert all(e["job_name"] == "甲" for e in by_job["events"])


def test_overview_no_longer_ships_events(client):
    body = client.get("/api/overview").json()
    assert "events" not in body
    assert "jobs" in body


def test_logs_page_renders(client):
    resp = client.get("/logs")
    assert resp.status_code == 200
    assert "记录" in resp.text
    assert "/static/app.css" in resp.text
