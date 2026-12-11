"""分享链接解析 + 「按链接/按路径建任务」的接口行为。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from pandl.web import app as server
from pandl.web import common as web_common  # create_app 与它用到的客户端都在这一层，打补丁要打在这里
from pandl.infra.config import build_config
from pandl.api.shares import ShareError, parse_share

LINKS = [
    ("https://www.alipan.com/s/abc123XYZ", "aliyun", "abc123XYZ", ""),
    ("https://www.aliyundrive.com/s/aBc9?pwd=9f2k", "aliyun", "aBc9", "9f2k"),
    ("https://pan.quark.cn/s/0f1e2d3c4b5a", "quark", "0f1e2d3c4b5a", ""),
    ("https://cloud.189.cn/web/share?code=QrAJbeZjaIBn", "tianyi", "QrAJbeZjaIBn", ""),
    ("https://cloud.189.cn/t/AbCdEf123", "tianyi", "AbCdEf123", ""),
    ("https://115.com/s/sw3xyz?password=x7k2", "p115", "sw3xyz", "x7k2"),
    ("https://115cdn.com/s/sw3xyz#password=x7k2", "p115", "sw3xyz", "x7k2"),
    ("https://yun.139.com/shareweb/#/w/i/2qidYz9AbCd", "mobile", "2qidYz9AbCd", ""),
    ("https://pan.baidu.com/s/1AbCd-_ef 提取码: 8x2p", "baidu", "1AbCd-_ef", "8x2p"),
    ("链接：https://www.123pan.com/s/AbC-dEf 提取码：5kq9", "p123", "AbC-dEf", "5kq9"),
]


@pytest.mark.parametrize("link,provider,share_id,pwd", LINKS)
def test_parse_known_links(link, provider, share_id, pwd):
    ref = parse_share(link)
    assert (ref.provider, ref.share_id, ref.pwd) == (provider, share_id, pwd)
    assert ref.label


def test_parse_takes_explicit_password():
    ref = parse_share("https://pan.quark.cn/s/abc", "zz9")
    assert ref.pwd == "zz9"


@pytest.mark.parametrize("bad,match", [
    ("https://example.com/s/x", "不认识的网盘"),
    ("看看这个", "没有认出链接"),
    ("https://pan.quark.cn/", "没找到分享 ID"),
])
def test_parse_errors_are_friendly(bad, match):
    with pytest.raises(ShareError, match=match):
        parse_share(bad)


RAW = {
    "openlist": {"base_url": "http://ol.local:5255", "token": "alist-x"},
    "pool": {"db_path": "{db}"},  # 每个用例换成自己的临时库，别写进真机的 data/pool.db
    "aria2": {"default": "NAS", "profiles": {"NAS": {"rpc_url": "http://a.local:6800/jsonrpc", "dest_dir": "/dl"}}},
    "drives": {
        "aliyun": {"mount": "/阿里云盘"},
        "quark": {"mount": "/夸克"},
    },
}


class FakeOpenList:

    async def storages(self):
        return []


    def __init__(self, *args, **kwargs):
        self.walked: list[tuple[str, str]] = []

    async def mount_capacities(self):
        return {}

    async def list_dir(self, path, *, refresh=False):
        if path == "/":
            return [
                {"name": "阿里云盘", "is_dir": True,
                 "mount_details": {"total_space": 105 * 1024**3, "used_space": 25 * 1024**3,
                                   "free_space": 80 * 1024**3}},
                {"name": "夸克", "is_dir": True},
                {"name": "随手记.txt", "is_dir": False, "size": 10},
            ]
        return [{"name": "Season 1", "is_dir": True}, {"name": "a.mkv", "is_dir": False, "size": 123}]

    async def stat(self, path):
        if path.endswith("a.mkv"):
            return {"name": "a.mkv", "is_dir": False, "size": 123, "modified": ""}
        return {"name": path.rstrip("/").rsplit("/", 1)[-1], "is_dir": True, "size": 0, "modified": ""}

    async def walk(self, mount, subpath="", *, recursive=True, max_files=5000):
        self.walked.append((mount, subpath))
        from pandl.api.openlist_api import RemoteFile

        return [RemoteFile(path=f"{mount}/{subpath}/a.mkv", rel_path=f"{subpath}/a.mkv", name="a.mkv", size=123)]

    async def get_link(self, path):
        from pandl.api.openlist_api import LinkInfo

        return LinkInfo(path=path, name="a.mkv", size=123, raw_url="http://cdn/a.mkv", header={}, provider="x")

    async def probe(self):
        return {"ok": True}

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
    monkeypatch.setattr(web_common, "OpenListClient", FakeOpenList)
    monkeypatch.setattr(web_common, "Aria2Client", FakeAria2)
    app = server.create_app(build_config(raw))
    with TestClient(app) as test_client:
        yield test_client


def test_parse_endpoint_routes_share_to_drive(client):
    data = client.get("/api/shares/parse", params={"url": "https://www.alipan.com/s/abc"}).json()
    assert data["ok"] is True
    assert data["provider"] == "aliyun"
    assert data["share_id"] == "abc"
    assert data["drive"]["key"] == "aliyun"
    assert data["ready"] is False
    assert "阿里云盘" in data["message"]
    assert "refresh_token" in data["message"]


def test_parse_endpoint_accepts_mounted_path(client):
    data = client.get("/api/shares/parse", params={"path": "/阿里云盘/Season 1"}).json()
    assert data["ready"] is True
    assert data["drive"]["key"] == "aliyun"
    assert data["subpath"] == "Season 1"


def test_parse_endpoint_reports_unknown_host(client):
    data = client.get("/api/shares/parse", params={"url": "https://example.com/s/x"}).json()
    assert data["ok"] is False
    assert "不认识的网盘" in data["message"]


def test_job_from_mounted_path(client):
    resp = client.post("/api/jobs", json={"path": "/阿里云盘/Season 1"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["files"] == 1
    jobs = client.get("/api/overview").json()["jobs"]
    assert jobs[0]["drive"] == "aliyun"
    assert jobs[0]["subpath"] == "Season 1"


def test_job_from_share_link_is_refused_with_reason(client):
    resp = client.post("/api/jobs", json={"url": "https://www.alipan.com/s/abc"})
    assert resp.status_code == 400
    assert "阿里云盘" in resp.json()["detail"]


def test_job_path_outside_mounts(client):
    resp = client.post("/api/jobs", json={"path": "/不存在的盘/x"})
    assert resp.status_code == 400
    assert "不在任何网盘挂载下" in resp.json()["detail"]


def test_browse_lists_mounts_with_capacity(client):
    data = client.get("/api/openlist/list", params={"path": "/"}).json()
    names = [e["name"] for e in data["entries"]]
    assert "阿里云盘" in names
    aliyun = next(e for e in data["entries"] if e["name"] == "阿里云盘")
    assert aliyun["is_dir"] is True
    assert aliyun["mount"] is True
    assert aliyun["drive"] == "aliyun"          # 已在池里，前端可以标出来
    assert aliyun["total_bytes"] == 105 * 1024**3 and aliyun["free_bytes"] == 80 * 1024**3
    quark = next(e for e in data["entries"] if e["name"] == "夸克")
    assert quark["total_bytes"] is None and quark["free_bytes"] is None
    files = [e for e in data["entries"] if not e["is_dir"]]
    assert all(not f["mount"] for f in files)


def test_browse_subdir_rows(client):
    data = client.get("/api/openlist/list", params={"path": "/阿里云盘"}).json()
    assert {e["name"] for e in data["entries"]} == {"Season 1", "a.mkv"}
    assert data["parent"] == "/"


def test_job_from_single_file(client):
    resp = client.post("/api/jobs", json={"path": "/阿里云盘/Season 1/a.mkv"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["files"] == 1
    job = client.get("/api/overview").json()["jobs"][0]
    # 单文件也把任务起点放在文件所在目录：树根 = 那个目录，树里就是这一个文件
    assert job["subpath"] == "Season 1"
    assert [e["rel_path"] for e in job["entries"]] == ["a.mkv"]
    assert not job["name"].endswith("根目录")
