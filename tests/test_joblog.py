"""任务日志：每个任务一份文件，从建立任务开始写，删任务也不删它。

它不是系统日志——记的是「这个任务都经历了什么」，所以断言都围绕这一件事：
建任务时有第一行、事件跟着写进来、任务删了文件还在。
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from pandl.api.aria2_api import Aria2Client
from pandl.api.openlist_api import OpenListClient
from pandl.infra import db, joblog
from pandl.infra.config import Aria2Conf, Config, DriveConf, build_config
from pandl.infra.db import Store
from pandl.server import create_app

from test_cloud_cleanup import FakeOpenList, tree_with
from test_pipeline import FakeAria2


def make_store(tmp_path) -> tuple[Store, "Path"]:  # noqa: F821 - Path 只用于类型提示
    logs = tmp_path / "logs"
    return Store(tmp_path / "pool.db", logs_dir=logs), logs


def test_creating_a_job_writes_the_first_log_line(tmp_path):

    store, logs = make_store(tmp_path)
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="剧集", name="混合状态任务")

    text = joblog.read(logs, job_id)
    assert "建立任务：混合状态任务（aliyun 剧集）" in text
    assert text.splitlines()[0].startswith("20")          # 有时间戳
    store.close()


def test_events_land_in_the_job_log_and_global_ones_do_not(tmp_path):

    store, logs = make_store(tmp_path)
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="", name="任务甲")

    store.event("info", "已提交 aria2（NAS）：剧集/S00.mkv", job_id=job_id)
    store.event("warn", "云端副本没清掉", job_id=job_id)
    store.event("info", "服务已启动")                      # 没 job_id：只进数据库

    text = joblog.read(logs, job_id)
    assert "已提交 aria2（NAS）：剧集/S00.mkv" in text
    assert "warn" in text and "云端副本没清掉" in text
    assert "服务已启动" not in text
    store.close()


def test_missing_log_file_reads_as_empty(tmp_path):

    store, logs = make_store(tmp_path)
    assert joblog.read(logs, "nope") == ""
    assert joblog.read(None, "nope") == ""
    store.close()


def test_store_without_logs_dir_still_works(tmp_path):
    """测试和临时脚本常常只给一个库文件：没有日志目录时事件照旧只写库。"""

    store = Store(tmp_path / "pool.db")
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="", name="无日志")
    store.event("info", "照常记录", job_id=job_id)
    assert store.list_events(limit=5)[0]["message"] == "照常记录"
    store.close()


def test_logs_dir_follows_settings(tmp_path):

    store, _logs = make_store(tmp_path)
    other = tmp_path / "elsewhere"
    store.set_logs_dir(other)
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="", name="换目录")
    assert joblog.read(other, job_id) != ""
    store.close()


def test_config_reads_logs_dir_and_keep_days(tmp_path):

    cfg = build_config(
        {
            "openlist": {"base_url": "http://ol.local:5255", "token": "t"},
            "pool": {"db_path": str(tmp_path / "pool.db")},
            "logs": {"dir": str(tmp_path / "mylogs"), "keep_days": 7},
        }
    )
    assert cfg.logs_dir == tmp_path / "mylogs"
    assert cfg.logs_keep_days == 7


def test_log_defaults_live_under_data(tmp_path):

    cfg = build_config(
        {"openlist": {"base_url": "http://ol.local:5255", "token": "t"}, "pool": {"db_path": str(tmp_path / "p.db")}}
    )
    assert cfg.logs_dir.name == "logs"
    assert cfg.logs_keep_days == 15


def _make_config(tmp_path) -> Config:
    return Config(
        openlist_base_url="http://ol.local:5255",
        openlist_token="t",
        db_path=tmp_path / "pool.db",
        poll_interval=0,
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl")},
        drives={"aliyun": DriveConf(key="aliyun", mount="/ali")},
        logs_dir=tmp_path / "logs",
    )


def _client(fake_ol):
    return OpenListClient("http://ol.local:5255", "t", transport=httpx.MockTransport(fake_ol.handler))


def _aria():
    return Aria2Client("http://aria2/jsonrpc", "", transport=httpx.MockTransport(FakeAria2().handler))


@pytest.mark.parametrize("gone", [False, True])
def test_log_api_reads_the_file_even_after_the_task_is_deleted(tmp_path, monkeypatch, gone):

    cfg = _make_config(tmp_path)
    fake_ol = FakeOpenList(tree_with())
    monkeypatch.setattr("pandl.web.common.OpenListClient", lambda *a, **kw: _client(fake_ol))
    monkeypatch.setattr("pandl.web.common.Aria2Client", lambda *a, **kw: _aria())

    with TestClient(create_app(cfg)) as client:
        state = client.app.state.pandl
        job_id = state.store.create_job(drive="aliyun", mount="/阿里云盘", subpath="影片", name="有日志的任务")
        state.store.event("info", "已提交 aria2（NAS）：影片/S00.mkv", job_id=job_id)
        if gone:
            client.post(f"/api/jobs/{job_id}/purge")           # 日志是病历，删任务不烧病历

        res = client.get(f"/api/jobs/{job_id}/log")

        assert res.status_code == 200, res.text
        body = res.json()
        assert body["job_id"] == job_id
        assert body["path"].endswith(f"{job_id}.log")
        assert "建立任务：有日志的任务" in body["text"]
        assert "已提交 aria2（NAS）：影片/S00.mkv" in body["text"]
