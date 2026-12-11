"""各家网盘的接线进度：谁能处理分享、谁能直连，「还没接」的说法只有一个来源。

这份测试盯的是 `api/providers.py`：它是「阿里/天翼/移动/115/百度/123 现在到哪一步了」
的唯一说法来源。以前同一句话散在三处（接口报错、网盘页提示、设置页的直连开关），
接一家要改三个地方，说法还各不相同。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pandl.api import providers
from pandl.api.shares import ShareRef, parse_share
from pandl.infra import settings
from pandl.infra.config import ConfigError, build_config

from test_shares import RAW, FakeAria2, FakeOpenList

ROOT = Path(__file__).resolve().parents[1]
SHARE_UNWIRED = ("p115", "baidu", "p123")
DIRECT_UNWIRED = ("p115", "baidu", "p123")


def test_the_wired_providers_handle_shares_and_can_go_direct():
    for wired in ("quark", "aliyun", "tianyi", "mobile"):
        assert providers.supports_shares(wired), wired
    for wired in ("quark", "tianyi", "mobile"):
        assert providers.supports_direct(wired), wired
    for other in SHARE_UNWIRED:
        assert not providers.supports_shares(other), other
    for other in DIRECT_UNWIRED:
        assert not providers.supports_direct(other), other


def test_share_transfer_is_only_claimed_where_we_know():
    """「分享文件」那一列：有明示证据的才说需不需要转存，其余一律「待确认」，不猜。

    夸克和阿里云盘都是「转存副本 → 换直链 → 下完删」这条路跑通的（阿里不转存直读
    实测取不到链）；天翼和移动两条路都通（移动的 B5 用真分享验过）。115/百度/123
    没验证过，就不能替它们答。
    """

    assert providers.needs_transfer("quark") is True
    assert providers.needs_transfer("aliyun") is True
    assert providers.needs_transfer("tianyi") is True
    assert providers.needs_transfer("mobile") is True
    for unconfirmed in ("p115", "baidu", "p123"):
        assert providers.needs_transfer(unconfirmed) is None, unconfirmed
    assert providers.needs_transfer("no-such-cloud") is None
    # 那一格还得能悬停问「为什么」：每家都有一句，别留空
    for code in providers.ADAPTERS:
        assert providers.share_note(code), code


def test_unknown_provider_is_reported_as_unknown():
    assert not providers.supports_shares("no-such-cloud")
    ref = ShareRef(provider="no-such-cloud", label="某网盘", share_id="x", pwd="", url="https://x/s/y")
    assert "还不认识" in providers.share_reason(ref)


@pytest.mark.parametrize(
    ("url", "provider", "needles"),
    [
        ("https://pan.baidu.com/s/1AbCdEf123", "baidu", ("百度网盘", "refresh_token")),
        ("https://www.123pan.com/s/AbCdEf-GHij", "p123", ("123 云盘", "Cookie")),
    ],
)
def test_reason_says_what_the_provider_needs(url, provider, needles):
    ref = parse_share(url)
    assert ref.provider == provider
    reason = providers.share_reason(ref)
    for needle in needles:
        assert needle in reason, reason
    # 不管哪家，都得告诉人现在能怎么办
    assert "OpenList" in reason


@pytest.mark.parametrize(
    ("url", "provider"),
    [
        ("https://www.alipan.com/s/AbCdEf12345", "aliyun"),
        ("https://cloud.189.cn/t/AbCdEf123", "tianyi"),
        ("https://yun.139.com/shareweb/#/w/i/AbCdEf123", "mobile"),
    ],
)
def test_wired_shares_need_no_reason_any_more(url, provider):
    """已经接了四家（夸克/阿里/天翼/移动），别再对它们说"还没接"。"""

    ref = parse_share(url)
    assert providers.share_reason(ref) == ""
    assert "开" not in providers.share_note(provider)


def test_direct_reason_for_a_wired_provider_is_empty():
    assert providers.direct_reason("quark") == ""
    assert "视频" in providers.direct_reason("aliyun")
    assert "还没写" in providers.direct_reason("p115")


def _cfg(tmp_path):
    raw = json.loads(json.dumps(RAW))
    raw["pool"]["db_path"] = str(tmp_path / "pool.db")
    return build_config(raw)


def test_normalize_refuses_direct_for_a_provider_that_cannot(tmp_path):
    cfg = _cfg(tmp_path)
    with pytest.raises(ConfigError, match="移动云盘"):
        settings.normalize(
            {"drives": [{"key": "mobile", "mount": "/移动", "direct": True}]}, cfg
        )


def test_normalize_refuses_direct_without_a_cookie(tmp_path):
    """直连只能用本项目自己填的 Cookie：没 Cookie 就开不了直连。"""
    cfg = _cfg(tmp_path)
    with pytest.raises(ConfigError, match="直连要用本项目自己填的 Cookie"):
        settings.normalize(
            {"drives": [{"key": "quark", "mount": "/夸克", "provider": "quark", "direct": True}]},
            cfg,
        )


def test_normalize_allows_direct_once_the_cookie_is_there(tmp_path):
    cfg = _cfg(tmp_path)
    patch = settings.normalize(
        {
            "drives": [
                {"key": "quark", "mount": "/夸克", "provider": "quark", "direct": True, "cookie": "MINE"}
            ]
        },
        cfg,
    )
    assert patch["drives"]["quark"]["direct"] is True
    assert patch["drives"]["quark"]["cookie"] == "MINE"


def test_settings_view_marks_direct_only_where_it_works(tmp_path):
    view = settings.view(_cfg(tmp_path))
    rows = {row["key"]: row for row in view["drives"]}
    assert rows["quark"]["direct_supported"] is True
    assert rows["aliyun"]["direct_supported"] is False
    assert rows.get("p115", {}).get("direct_supported") is not True


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from pandl import server
    from pandl.web import common as web_common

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


def test_inspect_endpoint_reports_the_shared_reason(client):
    data = client.get(
        "/api/shares/inspect", params={"url": "https://www.alipan.com/s/AbCdEf12345"}
    ).json()
    assert data["ok"] is True
    assert data["supported"] is False
    assert "阿里云盘" in data["message"] and "refresh_token" in data["message"]
    assert "目前只支持夸克" not in data["message"]


def test_create_job_rejects_a_provider_that_is_not_wired(client):
    res = client.post("/api/jobs", json={"url": "https://cloud.189.cn/t/AbCdEf123", "name": "试试"})
    assert res.status_code == 400
    assert "天翼云盘" in res.json()["detail"]


def test_the_old_wording_is_gone_from_the_source():
    """「目前只支持夸克」这种各写一句的老说法不该再冒出来。"""

    offenders = []
    for path in (ROOT / "src").rglob("*"):
        if path.suffix not in (".py", ".js", ".html", ".css") or not path.is_file():
            continue
        if "目前只支持夸克" in path.read_text(encoding="utf-8", errors="ignore"):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_aliyun_keeps_its_adapter_and_its_own_probe_label():
    assert providers.has_direct_adapter("aliyun") is True
    assert providers.has_direct_adapter("p115") is False
    assert providers.probe_label("quark") == "测试取直链"
    assert providers.probe_label("aliyun") == "测试取直链"
    assert providers.probe_label("tianyi") == "测试取直链"
    assert providers.probe_label("mobile") == "测试取直链"
    assert providers.probe_label("p115") == "测试取直链"
