"""取链策略：OpenList 给的地址（CDN 直链 / `/d/` / `/p/`）、夸克直链，以及套件的三级回落。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from pandl.infra import db
from pandl.api.aria2_api import Aria2Client
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.api.openlist_api import OpenListClient
from pandl.pool.pipeline import VIA_DIRECT, VIA_PROXY, VIA_QUARK, Worker
from pandl.api.quark_api import DESKTOP_UA
from pandl.pool.quark_account import QuarkAccount

from test_pipeline import FakeAria2


class FakeOpenListSigned:

    async def storages(self):
        return []


    """带 sign 的 OpenList：/api/fs/get 同时给 raw_url 和代理票据。"""

    def __init__(self, sign: str = "abc123", raw_url: str = "", header: dict | None = None):
        self.sign = sign
        self.raw_url = raw_url
        self.header = {"User-Agent": "ua"} if header is None else header
        self.proxied: list[str] = []
        self.proxy_status = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.proxied.append(str(request.url))
            if self.proxy_status:
                return httpx.Response(self.proxy_status, text="denied")
            return httpx.Response(206, content=b"ab", headers={"Content-Range": "bytes 0-1/100"})
        body = json.loads(request.content or b"{}")
        path = body["path"]
        data = {
            "name": Path(path).name,
            "size": 100,
            "is_dir": False,
            "raw_url": self.raw_url.format(name=Path(path).name)
            if self.raw_url
            else f"https://cdn.example/{Path(path).name}",
            "header": self.header,
            "provider": "AliyundriveOpen",
        }
        if self.sign:
            data["sign"] = self.sign
        return httpx.Response(200, json={"code": 200, "data": data})


class FakeQuark:
    """假装夸克：根目录一个「影片」目录，里面一个文件，download 给它一条直链。"""

    def __init__(self):
        self.calls: list[str] = []
        self.sweep = False
        self.empty = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/1/clouddrive/file/sort":
            pdir = request.url.params.get("pdir_fid")
            if self.empty:
                items = []
            elif pdir == "0":
                items = [{"fid": "d1", "file_name": "影片", "dir": True, "size": 0}]
            else:
                items = [{"fid": "f1", "file_name": "S01.mkv", "dir": False, "size": 123}]
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": items}})
        if request.url.path == "/1/clouddrive/file/download":
            if self.sweep:
                return httpx.Response(200, json={"status": 400, "code": 23018, "message": "大小超限"})
            return httpx.Response(200, json={"status": 200, "code": 0, "data": [
                {"fid": "f1", "download_url": "https://dl.quark.example/S01.mkv?sign=zzz"}
            ]})
        return httpx.Response(404, json={"code": 404, "message": "not found"})


def make_config(tmp_path: Path, **over) -> Config:
    base = dict(
        openlist_base_url="http://ol.local:5255",
        openlist_token="alist-test",
        db_path=tmp_path / "pool.db",
        poll_interval=0,
        max_attempts=2,
        retry_backoff=0,
        default_aria2="NAS",
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl")},
        drives={"aliyun": DriveConf(key="aliyun", mount="/ali")},
    )
    base.update(over)
    return Config(**base)


def build(cfg: Config, *, openlist=None, quarks=None):
    store = Store(cfg.db_path)
    fake_aria = FakeAria2()
    ol = openlist or OpenListClient(
        cfg.openlist_base_url, "t", transport=httpx.MockTransport(FakeOpenListSigned().handler)
    )
    aria = Aria2Client(cfg.aria2["NAS"].rpc_url, "", transport=httpx.MockTransport(fake_aria.handler))
    worker = Worker(cfg, store, ol, {name: aria for name in cfg.aria2}, quarks=quarks or {})
    return store, worker, fake_aria


def add_job(store: Store, *, aria2: str = "", count: int = 1) -> str:
    job_id = store.create_job(
        drive="aliyun", mount="/ali", subpath="影片", name="取链测试", aria2=aria2
    )
    store.add_entries(
        job_id, [(f"影片/S0{i}.mkv", f"S0{i}.mkv", 100) for i in range(count)]
    )
    return job_id


async def test_openlist_link_is_submitted_as_is(tmp_path):
    """OpenList 给什么就用什么：raw_url 是驱动直链时，aria2 直接拿它下，不额外拼 /d/ 或 /p/。"""

    cfg = make_config(tmp_path, aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc",
                                                       dest_dir="/dl")})
    fake_ol = FakeOpenListSigned()
    store, worker, fake_aria = build(
        cfg, openlist=OpenListClient(cfg.openlist_base_url, "t",
                                     transport=httpx.MockTransport(fake_ol.handler)),
        quarks={},
    )
    try:
        job_id = add_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["via"] == VIA_DIRECT
        assert entry["url_host"] == "cdn.example"
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"] == "https://cdn.example/S00.mkv"
        assert fake_aria.tasks["g1"]["options"]["header"] == ["User-Agent: ua"]
        assert fake_ol.proxied == []
    finally:
        store.close()


async def test_openlist_cdn_link_goes_through_its_own_d_entry(tmp_path):
    """OpenList 只给 CDN 真链、又不需要驱动 header 时，改用它自己的 /d/ 入口。

    这样交给 aria2 的地址和 OpenList 手动提交时逐字一致；403 也只打掉那一段连接，
    不会像直连那样把整条链接判死。
    """

    cfg = make_config(tmp_path, aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc",
                                                       dest_dir="/dl")})
    fake_ol = FakeOpenListSigned(sign="abc123", header={})
    store, worker, fake_aria = build(
        cfg, openlist=OpenListClient(cfg.openlist_base_url, "t",
                                     transport=httpx.MockTransport(fake_ol.handler)),
        quarks={},
    )
    try:
        job_id = add_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        uri = fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"]
        assert uri.startswith("http://ol.local:5255/d/")
        assert uri.endswith("?sign=abc123")
        assert entry["via"] == VIA_DIRECT
        assert entry["url_host"] == "ol.local:5255"
        assert not fake_aria.tasks["g1"]["options"].get("header")
        assert fake_ol.proxied, "应当先探一下 /d/ 能不能用"
    finally:
        store.close()


async def test_web_proxy_storage_still_gets_openlist_own_d_link(tmp_path):
    """开了 Web 代理、又不需要 header：还是按网页端那条 /d/ 提交，只是字节仍由它转发。"""

    cfg = make_config(tmp_path, aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc",
                                                       dest_dir="/dl")})
    fake_ol = FakeOpenListSigned(raw_url="http://ol.local:5255/p/{name}?sign=abc123", header={})
    store, worker, fake_aria = build(
        cfg, openlist=OpenListClient(cfg.openlist_base_url, "t",
                                     transport=httpx.MockTransport(fake_ol.handler)),
        quarks={},
    )
    try:
        job_id = add_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["via"] == VIA_PROXY
        assert entry["url_host"] == "ol.local:5255"
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"] == (
            "http://ol.local:5255/d/ali/%E5%BD%B1%E7%89%87/S00.mkv?sign=abc123"
        )
    finally:
        store.close()


def test_d_link_matches_the_frontend_encoding():
    """路径逐段按 encodeURIComponent，sign 原样；与网页端交给 aria2 的地址逐字相同。"""

    client = OpenListClient("http://ol.local:5255", "t", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"code": 200, "data": {}})))
    url = client.d_link("/天翼 盘/a b/第 1 集 (4K)!.mp4", "ab+dE=:0")
    assert url == "http://ol.local:5255/d/%E5%A4%A9%E7%BF%BC%20%E7%9B%98/a%20b/%E7%AC%AC%201%20%E9%9B%86%20(4K)!.mp4?sign=ab+dE=:0"


async def test_openlist_p_link_is_marked_as_proxy(tmp_path):
    """存储开了 Web 代理，raw_url 就是 OpenList 的 /p/：字节由它转发，别把网盘 header 交出去。"""

    cfg = make_config(tmp_path, aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc",
                                                       dest_dir="/dl")})
    fake_ol = FakeOpenListSigned(raw_url="http://ol.local:5255/p/{name}?sign=abc123")
    store, worker, fake_aria = build(
        cfg, openlist=OpenListClient(cfg.openlist_base_url, "t",
                                     transport=httpx.MockTransport(fake_ol.handler)),
        quarks={},
    )
    try:
        job_id = add_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["via"] == VIA_PROXY
        assert entry["url_host"] == "ol.local:5255"
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"] == (
            "http://ol.local:5255/p/S00.mkv?sign=abc123"
        )
        assert "header" not in fake_aria.tasks["g1"]["options"]
    finally:
        store.close()


async def test_openlist_d_link_counts_as_direct(tmp_path):
    """/d/ 只是 302 一跳，字节是网盘 CDN 给的：记「直链」，也不带驱动 header。"""

    cfg = make_config(tmp_path, aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc",
                                                       dest_dir="/dl")})
    fake_ol = FakeOpenListSigned(raw_url="http://ol.local:5255/d/{name}?sign=abc123")
    store, worker, fake_aria = build(
        cfg, openlist=OpenListClient(cfg.openlist_base_url, "t",
                                     transport=httpx.MockTransport(fake_ol.handler)),
        quarks={},
    )
    try:
        job_id = add_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["via"] == VIA_DIRECT
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"] == (
            "http://ol.local:5255/d/S00.mkv?sign=abc123"
        )
        assert "header" not in fake_aria.tasks["g1"]["options"]
    finally:
        store.close()


async def test_suite_falls_back_from_job_choice_to_default(tmp_path):
    """任务选了「Mac」就交给 Mac；任务没选、条目也没记时用默认套件。"""

    cfg = make_config(
        tmp_path,
        aria2={
            "NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl"),
            "Mac": Aria2Conf(name="Mac", rpc_url="http://mac/jsonrpc", dest_dir="/Users/x/Downloads"),
        },
        default_aria2="NAS",
    )
    store, worker, fake_aria = build(cfg)
    try:
        job_id = add_job(store, aria2="Mac")
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["aria2"] == "Mac"
        assert fake_aria.tasks["g1"]["options"]["dir"] == "/Users/x/Downloads/取链测试/影片"

        plain = add_job(store)
        await worker.tick()
        other = store.list_entries(job_id=plain)[0]
        assert other["aria2"] == "NAS"
    finally:
        store.close()


async def test_entry_suite_wins_over_job_suite(tmp_path):
    """条目已经落地在某台机器上时，续传必须回到那台（任务后来改了设置也不动它）。"""

    cfg = make_config(
        tmp_path,
        aria2={
            "NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl"),
            "Mac": Aria2Conf(name="Mac", rpc_url="http://mac/jsonrpc", dest_dir="/mac"),
        },
        default_aria2="NAS",
    )
    store, worker, fake_aria = build(cfg)
    try:
        job_id = add_job(store, aria2="Mac")
        entry = store.list_entries(job_id=job_id)[0]
        store.update_entry(entry["id"], aria2="NAS")  # 模拟上次提交落在 NAS 上
        await worker.tick()
        assert store.list_entries(job_id=job_id)[0]["aria2"] == "NAS"
    finally:
        store.close()


async def test_quark_direct_uses_api_link_and_headers(tmp_path):
    """勾了直连的夸克盘：本项目自己取一次性直链，并把 Cookie/Referer/UA 交给 aria2。"""

    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", direct=True,
                                    cookie="__pus=abc; __puus=def")},
    )
    fake_quark = FakeQuark()
    quark = QuarkAccount.open("quark", "__pus=abc; __puus=def", transport=httpx.MockTransport(fake_quark.handler))
    store, worker, fake_aria = build(cfg, quarks={"quark": quark})
    try:
        job_id = store.create_job(drive="quark", mount="/夸克", subpath="影片", name="夸克直链")
        store.add_entries(job_id, [("影片/S01.mkv", "S01.mkv", 123)])
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["via"] == VIA_QUARK
        assert entry["url_host"] == "dl.quark.example"
        task = fake_aria.tasks["g1"]
        assert task["files"][0]["uris"][0]["uri"].startswith("https://dl.quark.example/S01.mkv")
        assert task["options"]["header"] == [
            "Cookie: __pus=abc; __puus=def",
            "Referer: https://pan.quark.cn/",
            f"User-Agent: {DESKTOP_UA}",
        ]
    finally:
        store.close()
        await quark.aclose()


async def test_quark_size_limit_is_reported(tmp_path):
    """23018（超过账号直链上限）要变成一条能看懂的失败原因。"""

    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", direct=True,
                                    cookie="c=1")},
    )
    fake_quark = FakeQuark()
    fake_quark.sweep = True
    quark = QuarkAccount.open("quark", "c=1", transport=httpx.MockTransport(fake_quark.handler))
    store, worker, _aria = build(cfg, quarks={"quark": quark})
    try:
        job_id = store.create_job(drive="quark", mount="/夸克", subpath="影片", name="超限")
        store.add_entries(job_id, [("影片/S01.mkv", "S01.mkv", 123)])
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_RETRY
        assert "50GB" in entry["error"]
    finally:
        store.close()
        await quark.aclose()


async def test_quark_direct_without_cookie_fails_clearly(tmp_path):
    """勾了直连但没配 Cookie：失败原因要指到设置页，而不是「未创建客户端」。"""

    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", direct=True)},
    )
    store, worker, _aria = build(cfg)
    try:
        job_id = store.create_job(drive="quark", mount="/夸克", subpath="影片", name="没 Cookie")
        store.add_entries(job_id, [("影片/S01.mkv", "S01.mkv", 123)])
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_RETRY
        assert "Cookie" in entry["error"]
    finally:
        store.close()


async def test_removed_in_aria2_is_not_a_failure(tmp_path):
    """aria2 里被移除 ≠ 下载失败：条目记成已移除，不要自动重投。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria = build(cfg)
    try:
        job_id = add_job(store)
        await worker.tick()
        fake_aria.tasks["g1"]["status"] = "removed"
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_REMOVED
        assert entry["gid"] == ""
        assert store.get_job(job_id)["status"] == "completed"  # 移除也算这条到此为止
        await worker.tick()
        assert store.list_entries(job_id=job_id)[0]["status"] == db.STATUS_REMOVED
    finally:
        store.close()


async def test_waiting_keeps_entry_queued(tmp_path):
    """aria2 收下但还没轮到跑：状态仍是「排队中」，别显示成下载中。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria = build(cfg)
    try:
        job_id = add_job(store)
        await worker.tick()
        fake_aria.tasks["g1"]["status"] = "waiting"
        store.update_entry(store.list_entries(job_id=job_id)[0]["id"], status=db.STATUS_DOWNLOADING)
        await worker.tick()
        assert store.list_entries(job_id=job_id)[0]["status"] == db.STATUS_QUEUED
    finally:
        store.close()


async def test_big_and_small_entries_both_go_out(tmp_path):
    """没有容量闸了：同一轮里大文件小文件一起递出去，谁也不等谁。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria = build(cfg)
    try:
        job_id = store.create_job(drive="aliyun", mount="/ali", subpath="影片", name="大小混排")
        store.add_entries(job_id, [
            ("影片/small.mkv", "small.mkv", 1000),
            ("影片/huge.mkv", "huge.mkv", 2_000_000_000),
        ])
        await worker.tick()
        assert {e["name"]: e["status"] for e in store.list_entries(job_id=job_id)} == {
            "small.mkv": db.STATUS_QUEUED,
            "huge.mkv": db.STATUS_QUEUED,
        }
    finally:
        store.close()


def _events(store: Store, job_id: str) -> str:
    rows = store.list_events(job_id=job_id, limit=50)
    return "\n".join(r["message"] for r in rows)


async def test_quark_direct_mount_on_subfolder_learns_base(tmp_path):
    """挂载指向夸克里的子目录时，起点 fid 由挂载路径自己认（不用人填）。"""

    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克/影片", provider="quark", direct=True,
                                    cookie="__pus=abc")},
    )
    fake_quark = FakeQuark()
    quark = QuarkAccount.open("quark", "__pus=abc", transport=httpx.MockTransport(fake_quark.handler))
    store, worker, fake_aria = build(cfg, quarks={"quark": quark})
    try:
        job_id = store.create_job(drive="quark", mount="/夸克/影片", subpath="", name="子目录挂载")
        store.add_entries(job_id, [("S01.mkv", "S01.mkv", 123)])
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["via"] == VIA_QUARK
        # 起点认出来以后记在缓存里：再取链不该重新问一遍
        assert quark._bases["/夸克/影片"] == ("d1", "影片")
        before = len(fake_quark.calls)
        fid, label = await quark.resolve("S01.mkv", "/夸克/影片")
        assert (fid, label) == ("d1", "影片")
        assert len(fake_quark.calls) == before
    finally:
        store.close()
        await quark.aclose()


async def test_quark_ping_names_the_base_it_reads(tmp_path):
    """「测试直连」要把起点说清楚：读的是账号根目录，还是挂载对应的那个子目录。"""

    fake_quark = FakeQuark()
    quark = QuarkAccount.open("quark", "__pus=abc", transport=httpx.MockTransport(fake_quark.handler))
    try:
        root = await quark.ping("")
        assert root["level"] == "green"
        assert root["base"] == "账号根目录"
        assert "账号根目录" in root["message"]
        # 根目录只有一个「影片」目录，所以 1 项、0 个文件
        assert root["items"] == 1 and root["files"] == 0
        sub = await quark.ping("/夸克/影片")
        assert sub["base"] == "影片"
        assert "「账号根目录」" in sub["message"] and "「影片」" in sub["message"]
    finally:
        await quark.aclose()


class _FakeTree:
    def __init__(self, files):
        self.files = files

    async def walk(self, mount: str, subpath: str = "", *, recursive: bool = True, max_files: int = 5000):
        return list(self.files)


def _cdn(status: int = 206, seen: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.update({k.lower(): v for k, v in request.headers.items()})
        if status == 206:
            return httpx.Response(206, content=b"x", headers={"Content-Range": "bytes 0-0/123"})
        return httpx.Response(status, content=b"x" * 500)

    return httpx.MockTransport(handler)


async def test_direct_probe_reports_range_support():
    from pandl.api.openlist_api import RemoteFile
    from pandl.web.drives_routes import direct_sample

    quark = FakeQuark()
    account = QuarkAccount.open("quark", "CK=1", transport=httpx.MockTransport(quark.handler))
    tree = _FakeTree([RemoteFile(path="/夸克/影片/S01.mkv", rel_path="影片/S01.mkv", name="S01.mkv", size=123)])
    seen: dict = {}
    result = await direct_sample(tree, account, "/夸克", transport=_cdn(206, seen))
    assert result["ok"] is True
    assert result["supports_range"] is True
    assert result["sample"] == "S01.mkv"
    assert result["host"] == "dl.quark.example"
    assert seen["cookie"] == "CK=1"
    assert seen["referer"] == "https://pan.quark.cn/"
    await account.aclose()


async def test_direct_probe_says_single_connection_without_range():
    from pandl.api.openlist_api import RemoteFile
    from pandl.web.drives_routes import direct_sample

    quark = FakeQuark()
    account = QuarkAccount.open("quark", "CK=1", transport=httpx.MockTransport(quark.handler))
    tree = _FakeTree([RemoteFile(path="/夸克/影片/S01.mkv", rel_path="影片/S01.mkv", name="S01.mkv", size=123)])
    result = await direct_sample(tree, account, "/夸克", transport=_cdn(200))
    assert result["ok"] is True
    assert result["supports_range"] is False
    assert result["level"] == "yellow"
    assert "单连接" in result["message"]
    await account.aclose()


async def test_direct_probe_walks_quark_when_openlist_lists_nothing():
    from pandl.web.drives_routes import direct_sample

    quark = FakeQuark()
    account = QuarkAccount.open("quark", "CK=1", transport=httpx.MockTransport(quark.handler))
    result = await direct_sample(_FakeTree([]), account, "/夸克", transport=_cdn(206))
    assert result["ok"] is True
    assert result["supports_range"] is True
    assert result["sample"] == "S01.mkv"
    await account.aclose()


async def test_direct_probe_explains_size_limit_and_empty_drive():
    from pandl.api.openlist_api import RemoteFile
    from pandl.web.drives_routes import direct_sample

    quark = FakeQuark()
    quark.sweep = True
    account = QuarkAccount.open("quark", "CK=1", transport=httpx.MockTransport(quark.handler))
    tree = _FakeTree([RemoteFile(path="/夸克/影片/S01.mkv", rel_path="影片/S01.mkv", name="S01.mkv", size=123)])
    result = await direct_sample(tree, account, "/夸克", transport=_cdn(206))
    assert result["ok"] is False
    assert "50GB" in result["message"]
    empty_quark = FakeQuark()
    empty_quark.empty = True
    empty_account = QuarkAccount.open(
        "quark", "CK=1", transport=httpx.MockTransport(empty_quark.handler)
    )
    empty = await direct_sample(_FakeTree([]), empty_account, "/夸克", transport=_cdn(206))
    assert empty["ok"] is False
    assert "空目录" in empty["message"]
    await empty_account.aclose()
    await account.aclose()
