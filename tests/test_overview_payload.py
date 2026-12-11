"""`/api/overview` 的载荷：票据和提取码不该发给浏览器。

前端一次都没读过 `entries[].share_token` 和 `jobs[].share_pwd`，它们只是每 3 秒白跑一趟的字节
（`share_token` 还是几分钟就过期的分享票据）。库里照旧留着，后端自己要用。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from pandl.infra.config import DriveConf
from pandl.server import create_app

from test_cloud_cleanup import FakeOpenList, tree_with
from test_joblog import _aria, _client, _make_config


def test_store_keeps_the_database_private(tmp_path):
    """库文件里存着分享提取码：建成 0600，别让同机其它账号读到。"""

    import stat

    from pandl.infra.db import Store

    path = tmp_path / "pool.db"
    Store(path).close()

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_overview_does_not_ship_share_secrets(tmp_path, monkeypatch):

    cfg = _make_config(tmp_path)
    cfg.drives["quark"] = DriveConf(key="quark", mount="/夸克")
    fake_ol = FakeOpenList(tree_with())
    monkeypatch.setattr("pandl.web.common.OpenListClient", lambda *a, **kw: _client(fake_ol))
    monkeypatch.setattr("pandl.web.common.Aria2Client", lambda *a, **kw: _aria())

    with TestClient(create_app(cfg)) as client:
        store = client.app.state.pandl.store
        job_id = store.create_job(
            drive="quark", mount="/夸克", subpath="", name="分享任务",
            share_id="abc123", share_pwd="pwd-123", delete_after="cloud",
        )
        store.add_entries(job_id, [("剧集/S01.mkv", "S01.mkv", 100)])
        entry = store.list_entries(job_id=job_id)[0]
        store.update_entry(entry["id"], share_token="tok-secret", cloud_fid="f1", status="verified")

        job = client.get("/api/overview").json()["jobs"][0]

        assert "share_pwd" not in job
        assert "share_token" not in job["entries"][0]
        # 该给的还在：任务名、条目、来源
        assert job["name"] == "分享任务"
        assert job["share_id"] == "abc123"
        assert job["entries"][0]["rel_path"] == "剧集/S01.mkv"
        # 库里照旧留着
        assert store.get_entry(entry["id"])["share_token"] == "tok-secret"


def test_overview_lists_entries_in_directory_then_file_order(tmp_path, monkeypatch):
    """界面上的文件列表也按目录/文件名排：跟调度器下的是同一个顺序，别再按大小排。"""

    cfg = _make_config(tmp_path)
    fake_ol = FakeOpenList(tree_with())
    monkeypatch.setattr("pandl.web.common.OpenListClient", lambda *a, **kw: _client(fake_ol))
    monkeypatch.setattr("pandl.web.common.Aria2Client", lambda *a, **kw: _aria())

    with TestClient(create_app(cfg)) as client:
        store = client.app.state.pandl.store
        job_id = store.create_job(drive="aliyun", mount="/ali", subpath="影片", name="顺序")
        store.add_entries(job_id, [
            ("影片/b/02.mkv", "02.mkv", 900),
            ("影片/a/01.mkv", "01.mkv", 300),
            ("影片/b/01.mkv", "01.mkv", 800),
            ("影片/a/02.mkv", "02.mkv", 200),
        ])
        job = next(j for j in client.get("/api/overview").json()["jobs"] if j["id"] == job_id)
        assert [entry["rel_path"] for entry in job["entries"]] == [
            "影片/a/01.mkv",
            "影片/a/02.mkv",
            "影片/b/01.mkv",
            "影片/b/02.mkv",
        ]
