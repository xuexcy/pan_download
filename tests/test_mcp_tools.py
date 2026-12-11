"""MCP 工具层：真的按 agent 的调法走 tools/call，看落到账本里的是什么。

分享场景用 test_share_quark 里的 FakeQuarkShare（分享里是 Season 01/S01E01.mkv）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from pandl.infra import db
from pandl.pool.quark_account import QuarkAccount
from pandl.web.app import create_app
from pandl.web import submit as submit_mod
from pandl.web.mcp_server import _rpc_json

import httpx

from test_share_quark import FakeQuarkShare, make_config

TOKEN = "tok-0123456789abcdef"
SHARE = "https://pan.quark.cn/s/share123"
FILE = "S01E01.mkv"


def make_app(tmp_path, *, mount: str = ""):
    cfg = make_config(tmp_path, mount=mount)
    cfg.mcp_token = TOKEN
    cfg.poll_interval = 5
    app = create_app(cfg)
    return app, FakeQuarkShare()


def enter(app, fake):
    """进 lifespan（MCP 的 session manager 在里面起），并换上假的夸克账号。"""

    app.state.pandl.quarks["quark"] = QuarkAccount.open(
        "quark", app.state.pandl.cfg.drives["quark"].cookie,
        transport=httpx.MockTransport(fake.handler),
    )
    return TestClient(app)


def call(client, name: str, args: dict | None = None, rid: int = 9):
    headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}
    body = {
        "jsonrpc": "2.0",
        "id": rid,
        "method": "tools/call",
        "params": {"name": name, "arguments": args or {}},
    }
    res = client.post("/mcp/", headers=headers, json=body)
    payload = _rpc_json(res)
    return payload["result"]["structuredContent"]


# ---------------------------------------------------------------- submit_download


def test_submit_share_creates_a_job_that_is_ready_to_download(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        out = call(client, "submit_download", {"share_url": SHARE, "name": "第一集"})

        assert out["ok"] is True, out
        assert out["files"] == 1 and out["bytes"] == 500
        assert out["provider"] == "quark" and out["provider_label"] == "夸克网盘"
        assert out["share_id"] == "share123"

        job = app.state.pandl.store.get_job(out["job_id"])
        # agent 一次调用就要能下：不能停在「等挑文件」，configured_at 必须有值
        assert not job["await_pick"]
        assert float(job["configured_at"]) > 0
        assert not job["paused"]
        # 夸克的分享必须转存：默认走「先转存到自己盘，下完删副本」
        assert job["transfer"] == 1
        assert job["link_mode"] == ""
        assert job["delete_after"] == "cloud"

        entries = app.state.pandl.store.list_entries(job_id=out["job_id"])
        assert [item["rel_path"] for item in entries] == [FILE]
        assert entries[0]["status"] == db.STATUS_PENDING


def test_submitting_the_same_share_again_reuses_the_job(tmp_path):
    """同一条分享再提一次：不该冒出第二条任务，只把新文件补进去。"""

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        first = call(client, "submit_download", {"share_url": SHARE})
        again = call(client, "submit_download", {"share_url": SHARE}, rid=10)

        assert again["ok"] is True
        assert again["reused"] is True
        assert again["job_id"] == first["job_id"]
        assert again["files"] == 1
        assert len(app.state.pandl.store.list_jobs()) == 1


def test_paths_pick_a_subset_and_unknown_paths_are_reported(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        picked = call(client, "submit_download", {"share_url": SHARE, "paths": [FILE]})
        assert picked["ok"] is True and picked["files"] == 1
        assert picked["unmatched"] == []

        bad = call(
            client,
            "submit_download",
            {"share_url": SHARE, "paths": ["没有这一集.mkv"]},
            rid=11,
        )
        assert bad["ok"] is False
        assert bad["error_code"] == "path_not_found"


def test_unrecognized_share_comes_back_as_a_code(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        out = call(client, "submit_download", {"share_url": "https://example.com/abc"})
        assert out["ok"] is False
        assert out["error_code"] == "share_unrecognized"
        assert out["hint"]


def test_share_files_lists_paths_that_can_be_fed_back(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        listing = call(client, "share_files", {"share_url": SHARE})
        assert listing["ok"] is True
        assert listing["provider"] == "quark"
        assert listing["total_files"] == 1
        assert listing["files"][0]["path"] == FILE
        assert listing["files"][0]["name"] == "S01E01.mkv"
        assert listing["files"][0]["size"] == 500


# ---------------------------------------------------------------- 查询与控制


def test_status_list_and_failures_agree(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        made = call(client, "submit_download", {"share_url": SHARE})
        job_id = made["job_id"]

        one = call(client, "job_status", {"job_id": job_id})
        assert one["ok"] is True and one["job_id"] == job_id
        assert one["files"] == 1 and one["counts"] == {db.STATUS_PENDING: 1}
        assert one["entries"][0]["path"] == FILE
        assert one["percent"] == 0

        many = call(client, "job_status", {})
        assert many["count"] == 1 and many["jobs"][0]["job_id"] == job_id

        listed = call(client, "list_downloads", {})
        assert listed["count"] == 1
        assert "counts" not in listed["jobs"][0]

        failures = call(client, "job_failures", {})
        assert failures["ok"] is True and failures["count"] == 0 and failures["failures"] == []

        unknown = call(client, "job_status", {"job_id": "nope"})
        assert unknown["ok"] is False and unknown["error_code"] == "job_not_found"


def test_control_job_pauses_resumes_and_retries(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        job_id = call(client, "submit_download", {"share_url": SHARE})["job_id"]

        paused = call(client, "control_job", {"job_id": job_id, "action": "pause"})
        assert paused["ok"] is True
        assert app.state.pandl.store.get_job(job_id)["paused"] == 1

        resumed = call(client, "control_job", {"job_id": job_id, "action": "resume"}, rid=12)
        assert resumed["ok"] is True
        assert app.state.pandl.store.get_job(job_id)["paused"] == 0

        # 造一个失败条目，再让 retry_failed 把它接回队列
        entry = app.state.pandl.store.list_entries(job_id=job_id)[0]
        app.state.pandl.store.update_entry(entry["id"], status=db.STATUS_FAILED, attempts=3, error="断了")
        assert call(client, "job_failures", {"job_id": job_id})["count"] == 1

        retried = call(client, "control_job", {"job_id": job_id, "action": "retry_failed"}, rid=13)
        assert retried["ok"] is True and retried["retried"] == 1
        fresh = app.state.pandl.store.list_entries(job_id=job_id)[0]
        assert fresh["status"] == db.STATUS_PENDING and fresh["attempts"] == 0

        bogus = call(client, "control_job", {"job_id": job_id, "action": "explode"}, rid=14)
        assert bogus["ok"] is False and bogus["error_code"] == "unknown_action"


# ---------------------------------------------------------------- 新加的三处能力


def test_delete_after_is_only_meaningful_for_mount_paths(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        share = call(client, "submit_download", {"share_url": SHARE, "delete_after": True})
        # 分享的转存副本本来就是下完即删，这个参数不改变它
        assert share["ok"] is True
        assert share["delete_after"] == "cloud"


@pytest.mark.asyncio
async def test_submit_path_can_delete_the_original_after_download(tmp_path):

    from pandl.web.common import AppState

    cfg = make_config(tmp_path, mount="/夸克")
    state = AppState(cfg)
    state.openlist = FakeOpenList([("剧/S01E01.mkv", "S01E01.mkv", 700)])
    try:
        out = await submit_mod.submit_path(state, path="/夸克/剧", delete_after="cloud")
        assert out["delete_after"] == "cloud"
        assert state.store.get_job(out["job_id"])["delete_after"] == "cloud"
    finally:
        state.store.close()


def test_control_job_cleanup_cloud_does_not_blow_up_on_nothing_to_clean(tmp_path):
    """补删云端：这个任务没有「该删但没删掉」的条目时，回 {done: 0} 而不是报错。"""

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        job_id = call(client, "submit_download", {"share_url": SHARE})["job_id"]
        out = call(client, "control_job", {"job_id": job_id, "action": "cleanup_cloud"})
        assert out["ok"] is True and out["action"] == "cleanup_cloud"
        assert out["deleted"] == 0 and out["failed"] == 0


def test_job_log_returns_the_task_own_diary(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        job_id = call(client, "submit_download", {"share_url": SHARE})["job_id"]
        out = call(client, "job_log", {"job_id": job_id, "tail": 20})
        assert out["ok"] is True
        assert f"{job_id}.log" in out["path"]
        # 建任务那一刻就写了一条「建立任务：…」，所以至少有内容
        assert "建立任务" in out["text"]
        assert out["truncated"] is False or out["shown"] <= 20

        unknown = call(client, "job_log", {"job_id": "nope"})
        assert unknown["ok"] is False and unknown["error_code"] == "job_not_found"


def test_job_status_shows_per_file_aria2_and_via(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        job_id = call(client, "submit_download", {"share_url": SHARE, "aria2": "NAS"})["job_id"]
        out = call(client, "job_status", {"job_id": job_id})
        entry = out["entries"][0]
        assert entry["aria2"] == "NAS"
        assert "via" in entry and "cloud" in entry and "attempts" in entry


def test_job_status_says_why_a_running_job_is_stuck(tmp_path):

    app, fake = make_app(tmp_path)
    with enter(app, fake) as client:
        job_id = call(client, "submit_download", {"share_url": SHARE, "aria2": "NAS"})["job_id"]
        out = call(client, "job_status", {"job_id": job_id})
        # 没卡住就不发这个字段：说了"running"却一动不动，agent 只能干问
        assert "waiting" not in out
        assert out["aria2"] == "NAS" and out["aria2_choice"] == "NAS"

        state = app.state.pandl
        job = state.store.get_job(job_id)
        account = state.worker.accounts.state(job["drive"])
        state.worker._queue_notes[state.worker._note_key(account, state.worker.queue_kind(job))] = {
            "reason": "gate", "suite": "NAS", "at": 1.0,
        }
        state.worker._queue_waiting["NAS"] = 200
        out = call(client, "job_status", {"job_id": job_id})
        assert "排队" in out["waiting"]


# ---------------------------------------------------------------- 按路径提交


class FakeOpenList:
    """只要 stat / walk 两个方法：submit_path 走的就是这两步。"""

    def __init__(self, files):
        self.files = files

    async def stat(self, path):
        return {"name": path.rstrip("/").rsplit("/", 1)[-1], "is_dir": True, "size": 0}

    async def walk(self, mount, subpath="", *, recursive=True, max_files=5000):
        from pandl.api.openlist_api import RemoteFile

        out = []
        for rel_path, name, size in self.files:
            out.append(RemoteFile(f"/夸克/{rel_path}", rel_path, name, size))
        return out

    async def aclose(self):
        return None


@pytest.mark.asyncio
async def test_submit_path_turns_a_mount_dir_into_a_job(tmp_path):

    from pandl.web.common import AppState

    cfg = make_config(tmp_path, mount="/夸克")
    state = AppState(cfg)
    state.openlist = FakeOpenList(
        [("剧/S01E01.mkv", "S01E01.mkv", 700), ("剧/S01E02.mkv", "S01E02.mkv", 800)]
    )
    try:
        out = await submit_mod.submit_path(state, path="/夸克/剧", name="整季")

        assert out["ok"] is True, out
        assert out["files"] == 2 and out["bytes"] == 1500
        assert out["dest"]
        job = state.store.get_job(out["job_id"])
        assert not job["await_pick"] and float(job["configured_at"]) > 0
        # 没指定套件时账本里留空，摘要里回落到默认套件（跟网页同一个约定）
        assert out["aria2"] == "NAS"
        assert job["subpath"] == "剧"
        assert not job["transfer"]
    finally:
        state.store.close()


@pytest.mark.asyncio
async def test_submit_path_outside_every_mount_is_refused(tmp_path):

    from pandl.web.common import AppState

    cfg = make_config(tmp_path, mount="/夸克")
    state = AppState(cfg)
    state.openlist = FakeOpenList([])
    try:
        with pytest.raises(submit_mod.SubmitError) as caught:
            await submit_mod.submit_path(state, path="/别的盘/剧")

        assert caught.value.code == "path_not_mounted"
        assert "夸克" in caught.value.hint
    finally:
        state.store.close()
