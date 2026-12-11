"""链接指到分享里的某个子目录：那一层就是树根。

用户看到的现象：剪了 `https://pan.quark.cn/s/6bc50bac168e#/list/share/<fid>`（分享里的
`B ハ佡` 这一层），结果树上还套着 `B ハ佡`，落盘路径也变成
`<挂载>/<转存目录>/<任务名>/B ハ佡/4K HDR.mkv`——那一层不该再出现在自己的盘上。
"""

from __future__ import annotations

import httpx

from pandl.api.shares import parse_share
from pandl.infra.config import DriveConf
from pandl.pool.quark_account import QuarkAccount
from pandl.web.common import share_inspect

from test_share_quark import FakeQuarkShare, build, make_config

# 夸克的 fid 是 32 位十六进制，链接里的目录号就长这样
SDIR = "b0e36568ce7f492b83be4ecf24b55fc3"  # 分享里的 Season 01 这一层
SFILE = "e907ba13c3384dd4891e77a483498502"  # 里面那一集
STOK = "tok-1"


class FakeQuarkSubdir(FakeQuarkShare):
    """分享里有一层目录 + 一个文件；把文件当目录列时返回空（真夸克就是这样）。"""

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/1/clouddrive/share/sharepage/detail":
            self.calls.append(f"{request.method} {request.url.path}")
            pdir = request.url.params.get("pdir_fid") or "0"
            share = {"title": "测试分享", "fid_list": ["sr"]}
            if pdir in ("0", "sr"):  # "sr" 是分享根（fid_list 里那个）
                rows = [{"fid": SDIR, "file_name": "Season 01", "dir": True, "size": 0}]
            elif pdir == SDIR:
                rows = [{
                    "fid": SFILE, "file_name": "S01E01.mkv", "dir": False,
                    "size": 500, "share_fid_token": STOK,
                }]
            else:
                rows = []
            return httpx.Response(
                200, json={"status": 200, "code": 0, "data": {"share": share, "list": rows}}
            )
        return super().handler(request)


def test_link_into_a_folder_keeps_that_fid():
    """夸克 `#/list/share/<fid>`：认出那一层，别当成整条分享。"""

    ref = parse_share(f"https://pan.quark.cn/s/6bc50bac168e#/list/share/{SDIR}")
    assert ref.share_id == "6bc50bac168e"
    assert ref.fid == SDIR


def test_link_without_a_folder_has_no_fid():
    assert parse_share("https://pan.quark.cn/s/6bc50bac168e").fid == ""
    # 别的网盘的 # 是导航，不是目录，别乱认
    assert parse_share("https://yun.139.com/shareweb/#/w/i/2qidYz9AbCd").fid == ""


class _StubState:
    """share_inspect 只需要"账号里有哪些夸克客户端"。"""

    def __init__(self, quark) -> None:
        self.quarks = {"quark": quark}

    async def sync_accounts(self) -> None:
        return None


async def test_inspect_starts_at_the_linked_folder():
    """从 fid 那层往下列：rel_path 不带外层目录名，标题用那一层的名字。"""

    quark = _quark(FakeQuarkSubdir())
    try:
        title, files, root = await share_inspect(
            _StubState(quark),
            _drive(),
            parse_share(f"https://pan.quark.cn/s/share123#/list/share/{SDIR}"),
        )
    finally:
        await quark.aclose()

    assert root == SDIR
    assert [f["rel_path"] for f in files] == ["S01E01.mkv"]  # 没有再套一层 Season 01
    assert title == "Season 01"  # 顶层里查得到那一层的名字


async def test_link_to_a_file_keeps_its_real_path():
    """万一 fid 指的是文件而不是目录：退回整条分享，只留它自己（路径照实）。"""

    quark = _quark(FakeQuarkSubdir())
    try:
        _title, files, root = await share_inspect(
            _StubState(quark),
            _drive(),
            parse_share(f"https://pan.quark.cn/s/share123#/list/share/{SFILE}"),
        )
    finally:
        await quark.aclose()

    assert root == "sr"  # 树根退回分享根，`rel_path` 和"从根走"是同一套
    assert [f["rel_path"] for f in files] == ["Season 01/S01E01.mkv"]


async def test_transfer_lands_one_level_shallower(tmp_path):
    """任务记着树根，转存就落在 `<转存目录>/<任务名>/` 下，不再多一层目录名。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake_quark = build(cfg)
    try:
        job_id = store.create_job(
            drive="quark", mount="", subpath="", name="八仙", delete_after="cloud",
            share_id="share123", share_pwd="", provider="quark", share_root_fid=SDIR,
        )
        store.add_share_entries(job_id, [{
            "rel_path": "S01E01.mkv", "name": "S01E01.mkv", "size": 500,
            "share_fid": SFILE, "share_token": STOK,
        }])
        await worker.tick()

        assert store.list_entries(job_id=job_id)[0]["status"] == "queued"
        # 建目录只走了「转存根 + 任务名」，没有为 Season 01 再建一层
        assert fake_quark.created_dirs == [worker.SHARE_ROOT_NAME, "八仙"]
        assert fake_quark.saved_dirs == ["dir2"]
        # 重走分享时也从同一个根开始，才认得出 S01E01.mkv
        assert fake_quark.saved_fids == ["sf1"]  # build() 用的是父类的假夸克
    finally:
        store.close()


def _quark(fake: FakeQuarkShare) -> QuarkAccount:
    return QuarkAccount.open(
        "quark", "__pus=abc; __puus=def", transport=httpx.MockTransport(fake.handler)
    )


def _drive() -> DriveConf:
    return DriveConf(key="quark", mount="", provider="quark", cookie="__pus=abc; __puus=def")
