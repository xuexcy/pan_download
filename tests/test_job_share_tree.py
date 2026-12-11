import httpx
import pytest
from fastapi.testclient import TestClient

from pandl.infra import db
from pandl.pool.quark_account import QuarkAccount
from pandl.server import create_app

from test_share_quark import FakeQuarkShare, make_config


class TwoFileShare(FakeQuarkShare):
    def handler(self, request: httpx.Request) -> httpx.Response:
        if (
            request.url.path == "/1/clouddrive/share/sharepage/detail"
            and request.url.params.get("pdir_fid") != "0"
        ):
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "code": 0,
                    "data": {
                        "share": {"title": "测试分享", "fid_list": ["sr"]},
                        "list": [
                            {
                                "fid": "sf1",
                                "file_name": "S01E01.mkv",
                                "dir": False,
                                "size": 500,
                                "share_fid_token": "tok-1",
                            },
                            {
                                "fid": "sf2",
                                "file_name": "S01E02.mkv",
                                "dir": False,
                                "size": 600,
                                "share_fid_token": "tok-2",
                            },
                        ],
                    },
                },
            )
        return super().handler(request)


def make_client(tmp_path):
    cfg = make_config(tmp_path)
    app = create_app(cfg)
    fake = TwoFileShare()
    account = QuarkAccount.open(
        "quark", cfg.drives["quark"].cookie, transport=httpx.MockTransport(fake.handler)
    )
    app.state.pandl.quarks["quark"] = account
    return TestClient(app), app, fake


def make_share_job(client, app, paths):
    made = client.post(
        "/api/jobs",
        json={"url": "https://pan.quark.cn/s/share123", "name": "两集", "paths": paths},
    )
    assert made.status_code == 200, made.text
    return made.json()["job_id"]


def test_job_share_lists_the_whole_share_not_just_registered_entries(tmp_path):

    client, app, _fake = make_client(tmp_path)
    job_id = make_share_job(client, app, ["S01E01.mkv"])

    data = client.get(f"/api/jobs/{job_id}/share").json()
    assert data["ok"] is True
    assert data["files"] == 2
    assert data["bytes"] == 1100
    assert data["entries"] == {"S01E01.mkv": db.STATUS_PENDING}
    assert [node["rel_path"] for node in data["tree"]] == ["S01E01.mkv", "S01E02.mkv"]
    assert all(node["dir"] is False for node in data["tree"])


def test_pick_registers_a_file_that_was_not_in_the_task_yet(tmp_path):

    client, app, fake = make_client(tmp_path)
    job_id = make_share_job(client, app, ["S01E01.mkv"])
    assert len(app.state.pandl.store.list_entries(job_id=job_id)) == 1

    out = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["S01E02.mkv"]})
    assert out.status_code == 200, out.text
    body = out.json()
    assert body["appended"] is True and body["files"] == 1

    entries = {entry["rel_path"]: entry for entry in app.state.pandl.store.list_entries(job_id=job_id)}
    assert set(entries) == {"S01E01.mkv", "S01E02.mkv"}
    assert entries["S01E02.mkv"]["status"] == db.STATUS_PENDING
    assert entries["S01E02.mkv"]["share_fid"] == "sf2"
    assert app.state.pandl.store.get_job(job_id)["status"] != "completed"
    assert any("追加 1 个文件" in event["message"] for event in app.state.pandl.store.list_events(job_id=job_id))

    again = client.get(f"/api/jobs/{job_id}/share").json()
    assert set(again["entries"]) == {"S01E01.mkv", "S01E02.mkv"}


def test_pick_refuses_a_path_that_the_share_does_not_have(tmp_path):

    client, app, _fake = make_client(tmp_path)
    job_id = make_share_job(client, app, ["S01E01.mkv"])

    out = client.post(f"/api/jobs/{job_id}/pick", json={"paths": ["不存在.mkv"]})
    assert out.status_code == 400
    assert "不在这次记下的分享清单里" in out.json()["detail"]


def test_job_share_refuses_a_task_that_is_not_from_a_share(tmp_path):

    client, app, _fake = make_client(tmp_path)
    job_id = app.state.pandl.store.create_job(
        drive="quark", mount="/夸克", subpath="影片", name="普通任务"
    )

    out = client.get(f"/api/jobs/{job_id}/share")
    assert out.status_code == 400
    assert "不是分享任务" in out.json()["detail"]

    missing = client.get("/api/jobs/nope/share")
    assert missing.status_code == 404


def test_the_page_builds_the_tree_from_the_share():

    from pandl.infra.config import web_dir

    page = (web_dir() / "index.html").read_text(encoding="utf-8")
    assert "/api/jobs/${job.id}/share" in page
    assert "const shareRows = (tree, states)" in page
    assert "const fromShare = Boolean(job.share_id)" in page
    assert '"skipped", "deleted", "missing"' in page
    assert 'file.status === "missing"' in page
    assert "未下载" not in page


def test_overview_explains_how_a_share_job_gets_its_link(tmp_path):

    client, app, _fake = make_client(tmp_path)
    job_id = make_share_job(client, app, ["S01E01.mkv"])

    jobs = {job["id"]: job for job in client.get("/api/overview").json()["jobs"]}
    facts = jobs[job_id]["facts"]
    assert facts == {
        "provider": "quark",
        "provider_label": "夸克网盘",
        "configured": True,
        "transfer": True,
        "link": "本项目",
        "traffic": None,
    }


def test_overview_explains_a_mounted_job(tmp_path):

    client, app, _fake = make_client(tmp_path)
    job_id = app.state.pandl.store.create_job(
        drive="quark", mount="/夸克", subpath="影片", name="挂载任务"
    )

    facts = {job["id"]: job for job in client.get("/api/overview").json()["jobs"]}[job_id]["facts"]
    assert facts["provider_label"] == "夸克网盘"
    assert facts["transfer"] is False
    assert facts["link"] == "OpenList"
    assert facts["traffic"] is None


def test_the_page_shows_the_five_facts_under_the_title():

    from pandl.infra.config import web_dir

    page = (web_dir() / "index.html").read_text(encoding="utf-8")
    assert '<p class="job-facts"></p>' in page
    assert "const paintFacts = (job)" in page
    assert "需转存" in page and "不需转存" in page
    assert "下载链接：" in page
    assert "走 OpenList 流量" in page and "不过 OpenList 流量" in page
    assert "facts.traffic === true || facts.traffic === false" in page, "没有实际 via 时不要瞎猜流量走向"
    assert "paintFacts(job)" in page


def test_reading_the_tree_never_asks_the_share_again(tmp_path):

    client, app, fake = make_client(tmp_path)
    job_id = make_share_job(client, app, ["S01E01.mkv"])
    before = len(fake.calls)

    for _ in range(3):
        out = client.get(f"/api/jobs/{job_id}/share")
        assert out.status_code == 200
        assert out.json()["files"] == 2

    assert len(fake.calls) == before


def test_a_share_job_made_before_snapshots_shows_how_to_get_one(tmp_path):

    client, app, _fake = make_client(tmp_path)
    job_id = make_share_job(client, app, ["S01E01.mkv"])
    app.state.pandl.store.update_job(job_id, share_files="[]")

    body = client.get(f"/api/jobs/{job_id}/share").json()
    assert body["ok"] is True and body["files"] == 0 and body["stale"] is True
    assert "刷新清单" in body["message"]


def test_refresh_rereads_the_share_and_remembers_the_new_list(tmp_path):

    client, app, fake = make_client(tmp_path)
    job_id = make_share_job(client, app, ["S01E01.mkv"])
    app.state.pandl.store.update_job(job_id, share_files="[]")
    before = len(fake.calls)

    out = client.post(f"/api/jobs/{job_id}/share/refresh")
    assert out.status_code == 200
    body = out.json()
    assert body["files"] == 2 and body["stale"] is False
    assert len(fake.calls) > before

    again = client.get(f"/api/jobs/{job_id}/share").json()
    assert again["files"] == 2 and again["stale"] is False


def test_the_tree_has_a_refresh_button_and_no_select_all(tmp_path):

    from pandl.infra.config import web_dir

    page = (web_dir() / "index.html").read_text(encoding="utf-8")
    assert 'data-pick="refresh"' in page
    assert 'data-pick="all"' not in page
    assert "SHARE_TTL_MS" not in page
    assert "loadSharePanel(job, true)" in page


def test_the_tree_starts_with_nothing_ticked(tmp_path):

    from pandl.infra.config import web_dir

    page = (web_dir() / "index.html").read_text(encoding="utf-8")
    assert "chosen: new Set(picking" not in page
    assert "勾选要下的文件" in page
    assert "[...files.keys()]" not in page
