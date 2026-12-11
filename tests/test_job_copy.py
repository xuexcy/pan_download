"""「复制任务」：把已有任务的来源和提取码原样填进左上角那个新建表单。

复制不是「把整条任务克隆一份」：它只填第一步（任务名、链接/路径、提取码），
点保存走的还是 `POST /api/jobs`，所以下载方式、勾文件照旧各走一遍。
提取码平时不在 `/api/overview` 里（3 秒一次轮询不必带着它），只有复制时单独取一次。
"""

from __future__ import annotations

from pathlib import Path

from test_job_setup import client  # noqa: F401  复用假 OpenList / 假 aria2 的 client fixture

WEB = Path(__file__).resolve().parents[1] / "src" / "web"


def make_mount_job(client, name="剧集"):
    return client.app.state.pandl.store.create_job(
        drive="aliyun", mount="/阿里云盘", subpath="剧集", name=name
    )


def make_share_job(client, name="分享任务", **extra):
    body = dict(
        drive="aliyun", mount="/阿里云盘", subpath="", name=name,
        share_id="share123", share_url="https://www.alipan.com/s/share123",
        share_pwd="abcd", provider="aliyun",
    )
    body.update(extra)
    return client.app.state.pandl.store.create_job(**body)


def test_copy_of_a_mount_task_gives_back_the_path(client):
    job_id = make_mount_job(client)
    data = client.get(f"/api/jobs/{job_id}/copy").json()
    assert data["kind"] == "path"
    assert data["path"] == "/阿里云盘/剧集"
    assert data["url"] == "" and data["pwd"] == ""
    assert data["name"] == "剧集"
    assert data["copy_name"] == "剧集-副本"


def test_copy_of_a_share_task_gives_back_link_and_pwd(client):
    job_id = make_share_job(client)
    data = client.get(f"/api/jobs/{job_id}/copy").json()
    assert data["kind"] == "share"
    assert data["url"] == "https://www.alipan.com/s/share123"
    assert data["pwd"] == "abcd"
    assert data["path"] == ""
    assert data["copy_name"] == "分享任务-副本"


def test_overview_still_hides_the_pwd(client):
    job_id = make_share_job(client)
    job = client.get("/api/overview").json()["jobs"][0]
    assert "share_pwd" not in job
    assert client.get(f"/api/jobs/{job_id}/copy").json()["pwd"] == "abcd"


def test_old_share_task_without_url_gets_a_canonical_link(client):
    job_id = make_share_job(client, name="老任务", share_url="")
    assert client.get(f"/api/jobs/{job_id}/copy").json()["url"] == "https://www.alipan.com/s/share123"


def test_copy_name_steps_back_when_the_copy_exists(client):
    job_id = make_mount_job(client)
    make_mount_job(client, name="剧集-副本")
    assert client.get(f"/api/jobs/{job_id}/copy").json()["copy_name"] == "剧集-副本 (2)"


def test_copying_a_copy_does_not_stack_suffixes(client):
    make_mount_job(client, name="剧集")
    make_mount_job(client, name="剧集-副本")
    copy_id = make_mount_job(client, name="剧集-副本 (2)")
    # 复制的是「剧集-副本 (2)」：先摘掉旧后缀，再从「剧集-副本」往后排
    assert client.get(f"/api/jobs/{copy_id}/copy").json()["copy_name"] == "剧集-副本 (3)"


def test_copy_reports_a_missing_task(client):
    out = client.get("/api/jobs/nope/copy")
    assert out.status_code == 404
    assert "任务不存在" in out.json()["detail"]


def test_job_page_has_the_copy_button():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'data-act="copy"' in html
    assert "复制任务" in html
    assert "fillAddForm" in html


def test_new_task_jumps_to_its_own_page():
    """保存后要落在刚建的那条：地址栏 hash 不跟着改，refresh 会把选中拉回老任务。"""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "if (selected) location.hash = `job=${selected}`;" in html
