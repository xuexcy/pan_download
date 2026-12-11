"""新建任务先登记、再在右侧勾文件才开下。

以前「新建任务」是一条龙：表单里粘链接 → 立刻列目录 → 全下。文件几百个、只想挑几个的时候，
只能等它建完再去逐行点 ✕。现在表单只填名字/链接，勾选搬到了右侧详情里的树：

- 建任务时带 `pick`：任务挂着 `await_pick=1`（内部就是 `paused=1`，调度器本来就不碰暂停的任务）；
- 勾完 `POST /api/jobs/{id}/pick`：没勾的条目标 `skipped`（只是没勾，不是删除），任务放行；
- 「继续」对还没选的任务等于"全都要"，别的任务行为不变。

这里只测接口层的账本：谁在下、谁被丢掉、什么时候算已经开始了。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pandl.api.openlist_api import OpenListClient, RemoteFile
from pandl.infra.config import build_config
from pandl.infra.db import Store
from pandl.web import app as server
from pandl.web import common as web_common

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "web"

RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-x"},
    "pool": {"db_path": "{db}"},
    "aria2": {"default": "NAS", "profiles": {"NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "dest_dir": "/dl"}}},
    "drives": {"aliyun": {"mount": "/阿里云盘"}},
}

TREE = [
    ("S01E01.mkv", 100),
    ("S01E02.mkv", 200),
    ("幕后/花絮1.mkv", 50),
    ("幕后/花絮2.mkv", 60),
]


class SmallOpenList(OpenListClient):
    """一块盘、四五个文件，够看出来哪几条被留下。"""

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
    def __init__(self, *args, **kwargs):
        pass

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
    monkeypatch.setattr(web_common, "OpenListClient", SmallOpenList)
    monkeypatch.setattr(web_common, "Aria2Client", FakeAria2)
    with TestClient(server.create_app(build_config(raw))) as test_client:
        yield test_client


def make_job(client, **extra):
    resp = client.post("/api/jobs", json={"path": "/阿里云盘/剧集", "name": "剧集", **extra})
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def overview_job(client, job_id):
    data = client.get("/api/overview").json()
    return next(job for job in data["jobs"] if job["id"] == job_id)


def test_create_with_pick_waits_for_the_selection(client):
    job_id = make_job(client, pick=True)
    job = overview_job(client, job_id)
    assert job["await_pick"] == 1
    assert job["paused"] == 1, "待选的任务不能被调度器碰：靠 paused 挡住"
    assert {entry["status"] for entry in job["entries"]} == {"pending"}


def test_create_without_pick_starts_right_away(client):
    job = overview_job(client, make_job(client))
    assert job["await_pick"] == 0
    assert job["paused"] == 0


def test_pick_keeps_only_the_chosen_files(client):
    job_id = make_job(client, pick=True)
    resp = client.post(
        f"/api/jobs/{job_id}/pick",
        json={"paths": ["S01E01.mkv", "幕后/花絮2.mkv"]},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert (data["files"], data["bytes"], data["dropped"]) == (2, 160, 2)
    assert data["appended"] is False

    job = overview_job(client, job_id)
    assert job["await_pick"] == 0
    assert job["paused"] == 0
    kept = {e["rel_path"]: e["status"] for e in job["entries"]}
    assert kept["S01E01.mkv"] == "pending"
    assert kept["幕后/花絮2.mkv"] == "pending"
    assert kept["S01E02.mkv"] == "skipped"
    assert kept["幕后/花絮1.mkv"] == "skipped"
    # 事件里要留一句账，事后能查这条任务是怎么被筛过的
    events = client.get("/api/events", params={"job_id": job_id}).json()["events"]
    assert any("选了 2 个文件" in item["message"] for item in events)


def test_pick_needs_at_least_one_path(client):
    job_id = make_job(client, pick=True)
    resp = client.post(f"/api/jobs/{job_id}/pick", json={"paths": []})
    assert resp.status_code == 400
    assert "至少选一个" in resp.json()["detail"]


def test_pick_rejects_paths_that_are_not_in_the_job(client):
    job_id = make_job(client, pick=True)
    resp = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["不存在的.mkv"]})
    assert resp.status_code == 400
    assert "不在这条任务里" in resp.json()["detail"]


def test_picking_a_file_that_is_already_queued_is_rejected(client):
    """挑完再点同一个文件：它已经在队列里，不该被当成"重新下一次"。"""

    job_id = make_job(client, pick=True)
    first = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E01.mkv"]})
    assert first.status_code == 200
    again = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E01.mkv"]})
    assert again.status_code == 400
    assert "只有「已略过」的能加回来" in again.json()["detail"]


def test_a_skipped_file_can_be_added_back_while_the_job_runs(client):
    """挑文件时没勾的那批留着（skipped），之后还能从树上勾回来加进队列。"""

    job_id = make_job(client, pick=True)
    first = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E01.mkv"]})
    assert first.status_code == 200
    resp = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E02.mkv", "幕后/花絮1.mkv"]})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["appended"] is True
    assert (data["files"], data["bytes"]) == (2, 250)
    statuses = {e["rel_path"]: e["status"] for e in overview_job(client, job_id)["entries"]}
    assert statuses["S01E02.mkv"] == "pending"
    assert statuses["幕后/花絮1.mkv"] == "pending"
    assert statuses["S01E01.mkv"] == "pending"       # 原来那条不受影响
    events = client.get("/api/events", params={"job_id": job_id}).json()["events"]
    assert any("追加 2 个文件" in item["message"] for item in events)


def test_adding_back_revives_a_finished_job(client):
    """任务已经收尾了也要能加：否则勾回来的文件永远等不到调度。"""

    job_id = make_job(client, pick=True)
    client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E01.mkv"]})
    client.app.state.pandl.store.update_job(job_id, status="completed")
    resp = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E02.mkv"]})
    assert resp.status_code == 200, resp.text
    job = overview_job(client, job_id)
    assert job["status"] == "running"
    assert job["paused"] == 0


def test_resume_on_a_waiting_job_means_download_everything(client):
    job_id = make_job(client, pick=True)
    resp = client.post(f"/api/jobs/{job_id}/resume")
    assert resp.status_code == 200, resp.text
    assert resp.json().get("all") is True
    job = overview_job(client, job_id)
    assert job["await_pick"] == 0
    assert job["paused"] == 0
    assert all(entry["status"] == "pending" for entry in job["entries"])


# ------------------------------------------------------------------ 前端那半边
def test_form_only_asks_for_name_and_link():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "pick: true" in html, "新建任务要告诉后端先别开下"
    # 左侧不再显示识别结果、也不再在弹框里挑文件
    assert "parse-hint" not in html
    assert "pick-dialog" not in html
    assert "f-recursive" not in html


def test_detail_panel_has_the_file_tree():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'class="pick-panel"' in html
    assert "const paintPickPanel" in html
    assert "buildPickTree" in html
    # 树一直在，不因为「开始下载」就消失；日志也不再用弹窗，详情里就有一块
    assert 'class="job-log folded"' in html
    assert "loadInlineLog" in html
    # 树上的勾选走 pick 接口，而不是建任务时传 paths
    assert "/pick`" in html
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert ".pick-tree" in css and ".pick-row" in css


def test_job_state_texts_the_waiting_state():
    js = (WEB / "common.js").read_text(encoding="utf-8")
    assert 'pick: ["待选文件"' in js
    assert "if (job.await_pick" in js


def test_legacy_deleted_rows_split_by_their_cross_event(tmp_path):
    """老库里「挑文件没勾」和逐行 ✕ 都是 deleted；开库时靠 ✕ 事件把两者分开。

    没有事件的那行是挑文件丢弃的，归到 skipped；有「删掉这一行：…」事件的还是 deleted。
    跑过的行不再匹配，所以重复开库也不会把 ✕ 掉的行改掉。
    """

    path = tmp_path / "pool.db"
    store = Store(path)
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="剧集", name="老任务")
    store.add_entries(job_id, [("删掉的.mkv", "删掉的.mkv", 1), ("没勾的.mkv", "没勾的.mkv", 2)])
    by_path = {entry["rel_path"]: entry for entry in store.list_entries(job_id=job_id)}
    crossed, never = by_path["删掉的.mkv"], by_path["没勾的.mkv"]
    store.update_entry(crossed["id"], status="deleted")
    store.update_entry(never["id"], status="deleted")
    store.event(
        "info",
        f"删掉这一行：{crossed['rel_path']}（只停 aria2 里的任务，盘上和云端的文件都没动）",
        job_id=job_id,
        entry_id=crossed["id"],
    )
    store.close()

    for _ in range(2):   # 开两次：第二次证明这条 UPDATE 幂等
        again = Store(path)
        try:
            statuses = {e["rel_path"]: e["status"] for e in again.list_entries(job_id=job_id)}
        finally:
            again.close()
        assert statuses["删掉的.mkv"] == "deleted"
        assert statuses["没勾的.mkv"] == "skipped"


def test_rows_already_in_the_task_are_blue_checks_not_grey_ones():
    """已经在任务里的行要跟别的勾一样是蓝勾：只用 disabled 的话浏览器会画成灰勾。"""

    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert 'checked data-locked="1" tabindex="-1" aria-disabled="true"' in html, "首帧就得是勾上的，并且标明「点不动」"
    assert ".pick-check[data-locked] { pointer-events: none; }" in css, "挡点击靠 CSS，不能靠 disabled（禁用态是灰的）"
    assert "box.disabled = !mine && !pickable(path);" in html, "在任务里的行不许走 disabled 分支"
    assert "if (box.dataset.locked !== undefined) {" in html, "change 处理器要兜底还原"


def test_directories_already_in_the_task_keep_a_blue_check():
    """整条目录都在任务里时，目录那个框也不许是灰的：和文件行一样走 data-locked。"""

    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "const allMine = leaves.length > 0 && leaves.every(inTask);" in html, "整条目录都在任务里才算「勾不动」"
    assert "box.toggleAttribute(\"data-locked\", allMine);" in html, "目录框也要用 data-locked，别用 disabled"
    assert "box.disabled = !allMine && leaves.every((path) => !pickable(path));" in html, "只有「一个都勾不动」才禁用它"
    assert "rgb(var(--accent-rgb) / .45)" in css, "已经在任务里的勾要有一圈光晕，和这次刚勾上的分清"


def test_the_tree_says_nothing_about_skipped_rows():
    """没勾的行只有一个没勾上的复选框：树里不写状态字、列表里不出现，文案表里也没它。"""

    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'file.status === "skipped"' in html, "树上的状态标签要跳过没勾的行"
    assert 'e.status !== "skipped"' in html, "文件列表永远不画没勾的行"
    assert 'const ADDABLE = ["skipped", "deleted", "missing"];' in html, "勾上还要能加回队列；分享里新出现的文件也勾得动"
    assert "ADDABLE.includes(file.status)" in html, "上面那三种状态是唯一「能加回来」的判断"
    common = (WEB / "common.js").read_text(encoding="utf-8")
    assert "skipped" not in common, "skipped 不该有任何给用户看的文案"
