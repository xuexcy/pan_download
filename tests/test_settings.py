"""设置覆盖层、直链体检、配置接口的行为。"""

from __future__ import annotations

import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from pandl.pool import probe
from pandl.infra import settings
from pandl.infra.config import ConfigError, build_config, deep_merge, load_config

async def _body(data: bytes = b"x"):
    """给 MockTransport 用的异步体；同步 iter 会被 httpx 断言拒绝。"""
    yield data


RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-verysecretvalue", "timeout": 20},
    "pool": {"poll_interval": 5, "max_attempts": 3, "retry_backoff": 30},
    "aria2": {
        "default": "NAS",
        "profiles": {"NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "secret": "xuearia2", "dest_dir": "/dl"}},
    },
    "drives": {"aliyun": {"mount": "/阿里云盘"}, "quark": {"mount": "/夸克"}},
}


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    # db_path 一定要指向 tmp：默认值落在仓库的 data/pool.db 上，
    # 否则凡是拿 cfg 建 app 的测试都会往真实库写任务（曾经真的写过）。
    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("PAN_DL_CONFIG", str(path))
    monkeypatch.setenv("PAN_DL_SETTINGS", str(tmp_path / "conf" / "settings.json"))
    return build_config(raw)


def test_deep_merge_tombstone():
    merged = deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"b": None}})
    assert merged == {"a": {"c": 2}}


def test_mask_round_trip_is_noop(cfg):
    view = settings.view(cfg)
    assert view["openlist"]["token"] == settings.mask("alist-verysecretvalue")
    assert view["openlist"]["has_token"] is True
    patch = settings.normalize({"openlist": {"token": view["openlist"]["token"]}}, cfg)
    assert "token" not in patch.get("openlist", {})


def test_normalize_rejects_bad_url(cfg):
    with pytest.raises(ConfigError, match="http"):
        settings.normalize({"openlist": {"base_url": "ftp://x"}}, cfg)


def test_normalize_profile_without_secret_keeps_old(cfg):
    patch = settings.normalize({"aria2": {"profiles": [{"name": "NAS", "rpc_url": "http://b:6800/jsonrpc", "secret": ""}]}}, cfg)
    assert patch["aria2"]["profiles"]["NAS"]["secret"] == "xuearia2"
    assert patch["aria2"]["profiles"]["NAS"]["rpc_url"] == "http://b:6800/jsonrpc"


def test_normalize_tombstones_removed_drive(cfg):
    patch = settings.normalize({"drives": [{"key": "aliyun", "mount": "/阿里云盘"}]}, cfg)
    assert patch["drives"]["quark"] is None
    assert patch["drives"]["aliyun"]["mount"] == "/阿里云盘"


def test_save_patch_is_sparse_and_private(cfg, tmp_path, monkeypatch):
    path = tmp_path / "conf" / "settings.json"
    settings.save_patch({"pool": {"max_attempts": 3}}, None)
    assert json.loads(path.read_text(encoding="utf-8")) == {"pool": {"max_attempts": 3}}
    assert os.stat(path).st_mode & 0o777 == 0o600
    # 再改一处不应覆盖上一处
    settings.save_patch({"pool": {"poll_interval": 9}}, None)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"pool": {"max_attempts": 3, "poll_interval": 9}}


def test_candidate_raw_layers_override_above_yaml(cfg, monkeypatch):
    settings.save_patch({"pool": {"max_attempts": 7}})
    raw = settings.candidate_raw({})
    assert raw["pool"]["max_attempts"] == 7
    assert build_config(raw).max_attempts == 7


async def test_check_link_range_ok():
    def handler(request):
        assert request.headers["range"] == "bytes=0-0"
        return httpx.Response(
            206,
            headers={"content-range": "bytes 0-0/100", "content-type": "video/mp4"},
            content=_body(),
        )

    res = await probe.check_link("http://x/f", None, transport=httpx.MockTransport(handler))
    assert res["ok"] and res["supports_range"] and res["bytes"] == 1


async def test_check_link_without_range_support():
    def handler(request):
        return httpx.Response(200, content=_body(b"xxxxxxxxxx"))

    res = await probe.check_link("http://x/f", {"Cookie": "c=1"}, transport=httpx.MockTransport(handler))
    assert res["ok"] and not res["supports_range"] and res["status"] == 200


async def test_check_link_reports_http_error():
    def handler(request):
        return httpx.Response(403, content=b"no")

    res = await probe.check_link("http://x/f", None, transport=httpx.MockTransport(handler))
    assert not res["ok"] and "403" in res["error"]


def test_config_api_masks_and_rejects(cfg, tmp_path, monkeypatch):
    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        body = client.get("/api/config").json()
        assert body["openlist"]["has_token"] is True
        assert "verysecretvalue" not in json.dumps(body)

        # 什么都没改 = 不落盘
        assert client.put("/api/config", json={}).json()["changed"] is False

        bad = client.put("/api/config", json={"openlist": {"base_url": "ftp://x"}})
        assert bad.status_code == 400

        ok = client.put("/api/config", json={"pool": {"max_attempts": 4}}).json()
        assert ok["changed"] is True and ok["config"]["pool"]["max_attempts"] == 4
        assert (tmp_path / "conf" / "settings.json").exists()

        reset = client.post("/api/settings/reset").json()
        assert reset["config"]["pool"]["max_attempts"] == 3


def test_pages_are_served(cfg):
    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        for path, marker in (
            ("/", "下载任务"),
            ("/drives", "下载选中"),
            ("/logs", "失败重试"),
            ("/settings", "任务池"),
        ):
            res = client.get(path)
            assert res.status_code == 200 and marker in res.text
        assert client.get("/static/app.css").status_code == 200
        assert client.get("/static/common.js").status_code == 200


def test_pages_bust_static_cache(cfg):
    """页面里的 /static/* 要带 ?v=<mtime>，HTML 本身 no-store：
    否则浏览器可能拿旧 common.js 配新 index.html，脚本一报错整页就只剩"还没有任务"。"""
    import re

    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        for path in ("/", "/drives", "/logs", "/settings"):
            res = client.get(path)
            assert res.headers["cache-control"] == "no-store", path
            refs = re.findall(r'/static/[A-Za-z0-9_.-]+(\?v=\d+)?', res.text)
            assert refs, path
            assert all(ref.startswith("?v=") and ref[3:].isdigit() for ref in refs), path


def test_job_name_is_fixed_after_creation(cfg):
    """任务名建好就锁死：它同时是落盘目录名和云端转存目录名，改名会把文件劈成两半。

    接口留着只为交代原因（可读的 405），不是留个后门；库里和界面上的名字都不动。
    """
    from pandl.server import create_app

    app = create_app(cfg)
    with TestClient(app) as client:
        job_id = app.state.pandl.store.create_job(
            drive="aliyun", mount="/阿里云盘", subpath="S01", name="原名")
        assert client.patch("/api/jobs/nope", json={"name": "新名字"}).status_code == 404
        for body in ({"name": "   "}, {"name": "新名字"}, {"name": "a/b"}, {}):
            resp = client.patch(f"/api/jobs/{job_id}", json=body)
            assert resp.status_code == 405, body
            assert "任务名建好就不能改" in resp.json()["detail"]

        job = next(j for j in client.get("/api/overview").json()["jobs"] if j["id"] == job_id)
        assert job["name"] == "原名"
        assert job["dest"] == "/dl/原名"
        # 没有任何「任务改名」的账：这条路根本没走通
        notes = [e["message"] for e in client.get("/api/events").json()["events"]]
        assert not any("任务改名" in m for m in notes)

        # 建任务时的查重和字符校验还在（只是不再有 ignore_id 那个例外口）
        other = app.state.pandl.store.create_job(
            drive="aliyun", mount="/阿里云盘", subpath="S02", name="另一个任务")
        assert other != job_id


def test_overview_reports_dest(cfg):
    """详情头「下到哪」来自 /api/overview 的 dest：aria2 的 dest_dir + 任务子目录（和 pipeline.entry_dir 同源）。"""
    from pandl.server import create_app

    app = create_app(cfg)
    with TestClient(app) as client:
        job_id = app.state.pandl.store.create_job(
            drive="aliyun", mount="/阿里云盘", subpath="S01", name="样张")
        jobs = {j["id"]: j for j in client.get("/api/overview").json()["jobs"]}
        assert jobs[job_id]["dest"] == "/dl/样张"
        assert jobs[job_id]["aria2"] == "NAS"  # 条目没记套件 → 默认那套

        # 条目记了一个已经改名的旧套件：显示和 dest 都退回默认，别报错也别留空
        client.post(f"/api/jobs/{job_id}/pause", json={})
        app.state.pandl.store.add_entries(job_id, [("a.mkv", "", 1)])
        app.state.pandl.store.update_entry(
            app.state.pandl.store.list_entries(job_id=job_id)[0]["id"], aria2="NAS2")
        job = next(j for j in client.get("/api/overview").json()["jobs"] if j["id"] == job_id)
        assert job["aria2"] == "NAS" and job["dest"] == "/dl/样张"


def test_entry_action_api_guards(cfg):
    """单个文件的按钮走 /api/entries/{id}/{action}：状态对不上给 400，未知条目给 404。"""
    from pandl.server import create_app

    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.post("/api/entries/nope/pause").status_code == 404
        job_id = app.state.pandl.store.create_job(
            drive="aliyun", mount="/阿里云盘", subpath="S01", name="按钮")
        client.post(f"/api/jobs/{job_id}/pause", json={})  # 别让后台 tick 真的去取链
        app.state.pandl.store.add_entries(job_id, [("a.mkv", "a.mkv", 10)])
        entry_id = app.state.pandl.store.list_entries(job_id=job_id)[0]["id"]

        res = client.post(f"/api/entries/{entry_id}/pause")
        assert res.status_code == 400 and "排队中" in res.json()["detail"]
        # 待提交的文件没有 gid，点 ✕ 不需要碰 aria2，直接落到 deleted
        assert client.post(f"/api/entries/{entry_id}/delete").json() == {"ok": True, "status": "deleted"}
        job = next(j for j in client.get("/api/overview").json()["jobs"] if j["id"] == job_id)
        assert job["status"] == "completed"
        assert job["entries"][0]["status"] == "deleted"


def test_favicon_and_icon_links(cfg):
    """标签页图标：四个页面都要写 <link rel="icon">，/favicon.ico 也得能拿到。"""
    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        ico = client.get("/favicon.ico")
        assert ico.status_code == 200
        assert ico.headers["content-type"] == "image/x-icon"
        svg = client.get("/static/favicon.svg")
        assert svg.status_code == 200 and svg.headers["content-type"] == "image/svg+xml"
        for path in ("/", "/drives", "/logs", "/settings"):
            assert 'rel="icon"' in client.get(path).text, path


def _profile(name, original=None, rpc="http://a.local:6800/jsonrpc"):
    item = {"name": name, "rpc_url": rpc, "secret": "", "dest_dir": "/dl", "timeout": 15}
    if original:
        item["original"] = original
    return item


def test_aria2_rename_tombstones_old_key(cfg):
    patch = settings.normalize({"aria2": {"profiles": [_profile("NAS2", "NAS")], "default": "NAS"}}, cfg)
    profiles = patch["aria2"]["profiles"]
    assert profiles["NAS"] is None, "旧键要立墓碑，否则覆盖层里还留着同名的旧配置"
    assert profiles["NAS2"]["rpc_url"] == "http://a.local:6800/jsonrpc"
    assert patch["aria2"]["default"] == "NAS2", "默认套件要跟着改名走"


def test_aria2_rename_keeps_secret_and_conflicts(cfg):
    # 改名时 secret 留空 = 沿用旧值
    patch = settings.normalize({"aria2": {"profiles": [_profile("NAS2", "NAS")]}}, cfg)
    assert patch["aria2"]["profiles"]["NAS2"]["secret"] == "xuearia2"

    # 改成另一个已存在的名字 = 拒绝
    cfg.aria2["vps"] = cfg.aria2["NAS"].__class__(
        name="vps", rpc_url="http://b.local:6800/jsonrpc", secret="", dest_dir="/dl2"
    )
    with pytest.raises(ConfigError):
        settings.normalize({"aria2": {"profiles": [_profile("vps", "NAS")]}}, cfg)

    # 同一批里重名 = 拒绝
    with pytest.raises(ConfigError):
        settings.normalize({"aria2": {"profiles": [_profile("NAS", "NAS"), _profile("NAS")]}}, cfg)


def test_settings_page_blocks_duplicate_aria2_names(cfg):
    """设置页里套件名不许重名：重名就在发请求之前挡住、把两行标红（后端也拦，这里是早一步说清楚）。"""
    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        page = client.get("/settings").text
    assert "const duplicateName" in page and "markDup" in page
    assert "一套只能有一个名字" in page
    # 先挡再发：saveAll 里 duplicateName() 必须在那次 PUT 之前
    save_all = page[page.index("const saveAll"):]
    assert save_all.index("duplicateName()") < save_all.index('api("/api/config"')


def test_aria2_renames_lists_pairs(cfg):
    pairs = settings.aria2_renames([_profile("NAS2", "NAS"), _profile("NAS3", "NAS3")], cfg)
    assert pairs == [("NAS", "NAS2")]


def test_store_rename_aria2_moves_entries(tmp_path):
    from pandl.infra.db import Store

    store = Store(tmp_path / "pool.db")
    job_id = store.create_job(drive="aliyun", mount="/阿里云盘", subpath="Season 1", name="t")
    store.add_entries(job_id, [("/阿里云盘/Season 1/a.mkv", "a.mkv", 10)])
    entry = store.list_entries(job_id)[0]
    store.update_entry(entry["id"], status="queued", aria2="NAS")

    assert store.rename_aria2("NAS", "NAS2") == 1
    assert store.get_entry(entry["id"])["aria2"] == "NAS2"


def test_config_api_renames_aria2(cfg):
    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        res = client.put("/api/config", json={"aria2": {"profiles": [_profile("NAS2", "NAS")], "default": ""}})
        assert res.status_code == 200, res.text
        body = res.json()["config"]["aria2"]
        assert [p["name"] for p in body["profiles"]] == ["NAS2"]
        assert body["default"] == "NAS2"
        assert client.get("/api/config").json()["aria2"]["profiles"][0]["name"] == "NAS2"


def test_tombstone_survives_later_saves(cfg):
    """墓碑要留在覆盖层文件里：删掉一项后，再保存别的，被删的东西不能自己回来。"""
    from pandl.infra.config import apply_patch, build_config, deep_merge, read_overrides, read_raw

    settings.save_patch({"aria2": {"profiles": {"NAS": None, "NAS2": _profile("NAS2", "NAS")}}})
    settings.save_patch({"pool": {"max_attempts": 3}})

    overrides = read_overrides()
    assert overrides["aria2"]["profiles"].get("NAS", "missing") is None, "墓碑被后续保存吃掉了"
    merged = deep_merge(read_raw(), overrides)
    assert "NAS" not in merged["aria2"]["profiles"]
    assert list(build_config(merged).aria2) == ["NAS2"]


def test_rename_then_remove_second_profile(cfg):
    """改名一次、再删掉同名的一项：都不该把旧名字带回来。"""
    settings.save_patch({"aria2": {"profiles": {"NAS": None, "NAS2": _profile("NAS2", "NAS")},
                                   "default": "NAS2"}})
    settings.save_patch({"aria2": {"profiles": {"NAS2": None}, "default": ""}})
    from pandl.infra.config import build_config, deep_merge, read_overrides, read_raw

    merged = deep_merge(read_raw(), read_overrides())
    assert merged["aria2"]["profiles"] == {}


def test_remove_aria2_profile_writes_tombstone(cfg, tmp_path):
    """删掉一套 aria2 要在覆盖层里立墓碑 —— 否则读的时候从 yaml 底层浮回来。

    这里踩过一个坑：墓碑循环原来写成 `patch.get(name) is not None`，
    而"没出现过的键"取出来就是 None，于是删除永远不生效。
    """
    raw = deep_merge(RAW, {"aria2": {"profiles": {
        "NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "secret": "xuearia2", "dest_dir": "/dl"},
        "tmp1": {"rpc_url": "http://b.local:6800/jsonrpc", "dest_dir": "/tmp"},
    }}})
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    current = build_config(raw)

    patch = settings.normalize({"aria2": {"profiles": [
        {"name": "NAS", "rpc_url": "http://a.local:6800/jsonrpc", "secret": "", "dest_dir": "/dl", "timeout": 15},
    ]}}, current)
    assert patch["aria2"]["profiles"]["tmp1"] is None, patch

    settings.save_patch(patch)
    after = load_config()
    assert list(after.aria2) == ["NAS"], list(after.aria2)


def test_rename_still_tombstones_and_keeps_new(cfg, tmp_path):
    """改名和删除共用同一套墓碑逻辑，改完不能把新名字也标成 None。"""
    patch = settings.normalize({"aria2": {"profiles": [
        {"name": "NAS2", "original": "NAS", "rpc_url": "http://a.local:6800/jsonrpc", "secret": "", "dest_dir": "/dl", "timeout": 15},
    ], "default": "NAS"}}, cfg)
    profiles = patch["aria2"]["profiles"]
    assert profiles["NAS"] is None, profiles
    assert profiles["NAS2"]["rpc_url"] == "http://a.local:6800/jsonrpc", profiles
    assert patch["aria2"]["default"] == "NAS2", patch


def test_health_aria2s_covers_every_suite(tmp_path, monkeypatch):
    """右上角的灯要按 aria2 套件分开测：只测默认那套会让「另一台机器挂了」看不出来。

    两个套件都故意留空 rpc_url：后端会直接返回红，不去连网络，测起来不依赖外部。
    """
    from pandl.server import create_app

    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    raw["aria2"] = {
        "default": "NAS",
        "profiles": {
            "NAS": {"rpc_url": "", "dest_dir": "/dl"},
            "老机器": {"rpc_url": "", "dest_dir": "/old"},
        },
    }
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("PAN_DL_CONFIG", str(path))
    monkeypatch.setenv("PAN_DL_SETTINGS", str(tmp_path / "conf" / "settings.json"))

    with TestClient(create_app(build_config(raw))) as client:
        body = client.get("/api/health/aria2s").json()

    assert body["default"] == "NAS"
    assert [item["name"] for item in body["items"]] == ["NAS", "老机器"]
    assert [item["default"] for item in body["items"]] == [True, False]
    # 空地址 → 红，并说明原因（页面据此把灯画红）
    assert {item["level"] for item in body["items"]} == {"red"}
    assert all("RPC" in item["message"] for item in body["items"])


def test_drives_patch_stores_direct_cookie_and_keeps_mask(cfg):
    """网盘直连的三个新字段要能存下来；页面回传的掩码等于"没改"。"""

    body = {
        "drives": [
            {
                "key": "quark",
                "mount": "/夸克",
                "provider": "quark",
                "direct": True,
                "cookie": "abcd1234efgh",
                "root_fid": "fid-1",
                }
        ]
    }
    patch = settings.normalize(body, cfg)
    entry = patch["drives"]["quark"]
    assert entry["direct"] is True
    assert entry["cookie"] == "abcd1234efgh"
    assert entry["root_fid"] == "fid-1"

    current = build_config(settings.candidate_raw(patch))
    quark = current.drives["quark"]
    assert quark.direct is True and quark.cookie == "abcd1234efgh"

    # 第二次保存：cookie 位置是掩码，不该被当成新值写进去（也不该被清掉）
    masked = {"drives": [dict(body["drives"][0], cookie=settings.mask(quark.cookie))]}
    again = settings.normalize(masked, current)
    assert "cookie" not in again["drives"]["quark"]


def test_refresh_token_is_stored_masked_and_never_echoed(cfg):
    """阿里云盘扫码换来的 refresh_token 走和 Cookie 一样的一条路：只回掩码，回传掩码 = 没改。"""

    body = {"drives": [{"key": "aliyun", "mount": "/阿里云盘", "provider": "aliyun",
                        "refresh_token": "rt-abcdef123456"}]}
    patch = settings.normalize(body, cfg)
    assert patch["drives"]["aliyun"]["refresh_token"] == "rt-abcdef123456"

    current = build_config(settings.candidate_raw(patch))
    assert current.drives["aliyun"].refresh_token == "rt-abcdef123456"

    view = settings.view(current)
    row = next(item for item in view["drives"] if item["key"] == "aliyun")
    assert row["has_refresh_token"] is True
    assert row["refresh_token"] == settings.mask("rt-abcdef123456")
    assert "rt-abcdef123456" not in json.dumps(view, ensure_ascii=False)

    again = settings.normalize(
        {"drives": [{"key": "aliyun", "mount": "/阿里云盘", "refresh_token": row["refresh_token"]}]},
        current,
    )
    assert "refresh_token" not in again["drives"]["aliyun"]


def test_share_root_defaults_to_pan_download_and_can_be_renamed(cfg):
    """分享转存目录名：不填就是 pan_download；能改，但只能是一个目录名。"""

    assert cfg.drives["quark"].share_root == "pan_download"

    body = {"drives": [{"key": "quark", "mount": "/夸克", "provider": "quark", "share_root": "转存暂存"}]}
    patch = settings.normalize(body, cfg)
    assert patch["drives"]["quark"]["share_root"] == "转存暂存"
    current = build_config(settings.candidate_raw(patch))
    assert current.drives["quark"].share_root == "转存暂存"

    # 留空 / 只写斜杠 = 回到默认值
    blank = settings.normalize(
        {"drives": [{"key": "quark", "mount": "/夸克", "share_root": "/"}]}, current
    )
    assert blank["drives"]["quark"]["share_root"] == "pan_download"

    for bad in ("a/b", "..", "x:y"):
        with pytest.raises(ConfigError):
            settings.normalize(
                {"drives": [{"key": "quark", "mount": "/夸克", "share_root": bad}]}, current
            )


def test_drives_patch_rejects_direct_for_other_providers(cfg):
    body = {"drives": [{"key": "p115", "mount": "/ty", "provider": "p115", "direct": True}]}
    with pytest.raises(ConfigError) as err:
        settings.normalize(body, cfg)
    assert "直连还没写" in str(err.value)


def test_drive_rows_expose_direct_settings_but_settings_page_does_not(tmp_path, monkeypatch):
    """网盘的设置住在 /drives 的齿轮弹窗里：`/api/drives` 要给出直连那几项，
    设置页不该再有网盘面板（两边都能改会互相覆盖）。"""

    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    raw["drives"]["quark"].update(
        {"provider": "quark", "direct": True, "cookie": "abcd1234efgh", "root_fid": "fid-9"}
    )
    path = tmp_path / "pool.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("PAN_DL_CONFIG", str(path))
    monkeypatch.setenv("PAN_DL_SETTINGS", str(tmp_path / "conf" / "settings.json"))
    cfg = build_config(raw)

    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        rows = {row["key"]: row for row in client.get("/api/drives").json()}
        html = client.get("/settings").text

    quark = rows["quark"]
    assert quark["direct"] is True and quark["direct_supported"] is True
    assert quark["root_fid"] == "fid-9"
    assert quark["has_cookie"] is True
    assert "web_proxy" in quark, "网盘页要能标出这条 OpenList 存储开没开 Web 代理"
    assert "abcd1234efgh" not in quark["cookie"]  # 只回掩码
    assert rows["aliyun"]["direct_supported"] is False
    # 「分享文件」那一列：夸克和阿里云盘的分享都接了，两家都要先转存副本
    assert quark["share_supported"] is True and quark["share_transfer"] is True
    assert quark["share_note"], "悬浮要说得清为什么要转存"
    assert rows["aliyun"]["share_supported"] is True
    assert rows["aliyun"]["share_transfer"] is True
    assert rows["aliyun"]["share_note"]
    assert 'id="drives-box"' not in html


def test_drives_patch_accepts_a_local_drive_echoing_its_key_as_provider(cfg):
    """页面把 key 派生出来的 provider_code 原样回传（本地盘 key=vol2 → "vol2"）。
    这种写法要按「没填」处理，不然在线保存会报「provider 不认识」。"""

    body = {
        "drives": [
            {"key": "vol2", "mount": "/飞牛-共享", "provider": "vol2"},
            {"key": "quark", "mount": "/夸克", "provider": "quark"},
        ]
    }
    patch = settings.normalize(body, cfg)
    assert patch["drives"]["vol2"]["provider"] == ""
    assert patch["drives"]["quark"]["provider"] == "quark"


def test_drives_patch_still_rejects_a_provider_nobody_knows(cfg):
    body = {"drives": [{"key": "vol2", "mount": "/飞牛-共享", "provider": "nextcloud"}]}
    with pytest.raises(ConfigError) as err:
        settings.normalize(body, cfg)
    assert "provider 不认识" in str(err.value)


def test_patch_drive_touches_only_the_one_drive(cfg):
    """齿轮里点保存只提交这一块盘：别的盘不能被顺手写掉（曾经整表提交，
    本地盘那行的 provider 派生成 key，直接报"provider 不认识"）。"""

    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        before = {row["key"]: row for row in client.get("/api/drives").json()}
        res = client.patch("/api/drives/quark", json={"share_root": "转存暂存", "direct": False})
        assert res.status_code == 200, res.text
        after = {row["key"]: row for row in client.get("/api/drives").json()}
        assert after.keys() == before.keys()
        assert after["quark"]["share_root"] == "转存暂存"
        assert after["aliyun"]["mount"] == before["aliyun"]["mount"]
        assert after["aliyun"]["share_root"] == before["aliyun"]["share_root"]


def test_patch_drive_keeps_credentials_that_were_not_submitted(cfg):
    """不提交凭据 = 保留；提交空串 = 清掉。"""

    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        saved = client.put("/api/config", json={"drives": [{"key": "quark", "mount": "/夸克",
                                                             "provider": "quark", "cookie": "abcd1234efgh"}]})
        assert saved.status_code == 200, saved.text
        assert client.patch("/api/drives/quark", json={"share_root": "x"}).status_code == 200
        row = next(r for r in client.get("/api/config").json()["drives"] if r["key"] == "quark")
        assert row["cookie"] == settings.mask("abcd1234efgh")
        cleared = client.patch("/api/drives/quark", json={"cookie": ""})
        assert cleared.status_code == 200, cleared.text
        row = next(r for r in client.get("/api/config").json()["drives"] if r["key"] == "quark")
        assert row["has_cookie"] is False


def test_patch_drive_rejects_a_key_that_is_not_there(cfg):
    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        res = client.patch("/api/drives/nowhere", json={"share_root": "x"})
        assert res.status_code == 400
        assert "没有网盘" in res.json()["detail"]


def test_the_gear_dialog_saves_one_drive_not_the_whole_list(cfg):
    """页面里齿轮保存必须是单盘 PATCH，不能再把每一行拼成整表提交。"""

    from pandl.server import create_app

    with TestClient(create_app(cfg)) as client:
        html = client.get("/drives").text
    assert 'method: "PATCH", body: patch' in html
    assert 'const savePayload' not in html  # 没有别的"整表"入口
    assert html.count('/api/drives/${encodeURIComponent(cookieKey)}`, { method: "PATCH"') == 2


def test_override_layer_lives_under_data_not_conf():
    """凭据覆盖层归 data/：conf/ 是能公开的基线，混进 Cookie 就会跟着配置一起外流。"""
    from pandl.infra.config import settings_path

    # 测试里 DATA_DIR 被指到 tmp，所以只看"文件名 settings.json、父目录叫 data"
    target = settings_path()
    assert target.name == "settings.json"
    assert target.parent.name == "data"
