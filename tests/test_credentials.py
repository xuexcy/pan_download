"""本项目只用自己填的 Cookie，绝不向 OpenList 同挂载存储借。

之前的版本有一批「借 OpenList cookie / root_fid」的测试；新约束下这条路已删除，
测试改为锁定新行为：有就用、没有就空、来源只认「设置里填的」。
"""
from pandl.infra.config import DriveConf
from pandl.web.common import quark_cookie, share_account


def quark(mount="/夸克", cookie=""):
    return DriveConf(key="quark", mount=mount, provider="quark", cookie=cookie)


class Cfg:
    def __init__(self, drives):
        self.drives = {d.key: d for d in drives}


def test_cookie_only_from_config():
    cookie, source = quark_cookie(quark(cookie="MINE"))
    assert cookie == "MINE"
    assert source == "设置里填的"


def test_no_cookie_returns_empty_no_matter_the_mount():
    cookie, source = quark_cookie(quark(cookie=""))
    assert cookie == ""
    assert source == ""


def test_no_borrowing_helpers_exist():
    """借 cookie / root_fid 的函数已删，防止有人偷偷把这条路加回来。"""
    import pandl.web.common as common
    assert not hasattr(common, "borrowed_cookie")
    assert not hasattr(common, "borrowed_root_fid")


def test_share_account_only_picks_drive_with_cookie():
    no_cookie = DriveConf(key="first", mount="/a", provider="quark", cookie="")
    with_cookie = DriveConf(key="second", mount="/b", provider="quark", cookie="MINE")
    assert share_account(Cfg([no_cookie, with_cookie]), "quark").key == "second"


def test_share_account_none_when_no_cookie_anywhere():
    no_cookie = DriveConf(key="first", mount="/a", provider="quark", cookie="")
    assert share_account(Cfg([no_cookie]), "quark") is None


def test_share_account_none_when_provider_missing():
    other = DriveConf(key="ali", mount="/a", provider="aliyun", cookie="CK")
    assert share_account(Cfg([other]), "quark") is None
