"""网盘账号齿轮里的「分享默认下法」：两条路都通的盘（天翼、移动云盘）选一个当默认。

新建分享任务时不带 link_mode：默认值来自这里。没配过就按厂商说法（要转存就转存），
配过 `direct` 就是「不转存」。夸克 / 阿里只能转存，配 `direct` 要在保存设置时就拒掉，
不能等取链那一刻才报错。
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pandl.infra import settings
from pandl.infra.config import Config, ConfigError, DriveConf
from pandl.infra.db import Store

ROOT = Path(__file__).resolve().parents[1]


def make_config(tmp_path: Path, *, share_default: str = "") -> Config:
    return Config(
        openlist_base_url="http://ol.local:5255",
        openlist_token="alist-test",
        db_path=tmp_path / "pool.db",
        poll_interval=0,
        max_attempts=2,
        retry_backoff=0,
        default_aria2="NAS",
        aria2={},
        drives={
            "mobile": DriveConf(
                key="mobile",
                mount="/移动云盘",
                provider="mobile",
                direct=True,
                authorization=base64.b64encode(b"pc:13686425920:tok-abc").decode(),
                share_default=share_default,
            ),
            "quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__puus=1"),
        },
    )


def share_job(cfg: Config, *, drive: str = "mobile", provider: str = "mobile") -> str:
    store = Store(cfg.db_path)
    try:
        return store.create_job(
            drive=drive,
            mount="",
            subpath="",
            name="分享默认",
            share_id="2mknYYEZQeneb",
            provider=provider,
            await_pick=True,
            configured_at=0.0,
        )
    finally:
        store.close()


def _client(tmp_path, *, share_default: str = "") -> tuple[TestClient, Config]:
    from pandl.server import create_app

    cfg = make_config(tmp_path, share_default=share_default)
    return TestClient(create_app(cfg)), cfg


def test_default_is_transfer_until_the_drive_says_otherwise(tmp_path):
    client, cfg = _client(tmp_path)
    job_id = share_job(cfg)
    view = client.get(f"/api/jobs/{job_id}/setup").json()
    assert view["share"] is True
    assert view["default"]["transfer"] is True
    # 移动云盘两条路都通：下拉里两个值都要在
    assert view["allowed"]["transfer"] == [True, False]


def test_drive_can_default_to_no_transfer(tmp_path):
    client, cfg = _client(tmp_path, share_default="direct")
    job_id = share_job(cfg)
    view = client.get(f"/api/jobs/{job_id}/setup").json()
    assert view["default"]["transfer"] is False
    assert view["default"]["link"] == "project", "不转存只能是本项目按分享取链"
    assert view["allowed"]["transfer"] == [True, False], "默认是不转存，但这次还能改回转存"


def test_explicit_transfer_default_beats_the_provider_wording(tmp_path):
    client, cfg = _client(tmp_path, share_default="transfer")
    job_id = share_job(cfg)
    assert client.get(f"/api/jobs/{job_id}/setup").json()["default"]["transfer"] is True


def test_settings_take_direct_only_where_both_paths_work(tmp_path):
    cfg = make_config(tmp_path)
    patch = settings.normalize(
        {"drives": [{"key": "mobile", "mount": "/移动云盘", "provider": "mobile", "share_default": "direct"}]},
        cfg,
    )
    assert patch["drives"]["mobile"]["share_default"] == "direct"

    with pytest.raises(ConfigError) as err:
        settings.normalize(
            {"drives": [{"key": "quark", "mount": "/夸克", "provider": "quark", "share_default": "direct"}]},
            cfg,
        )
    assert "只能先转存" in str(err.value)


def test_settings_reject_an_unknown_default(tmp_path):
    cfg = make_config(tmp_path)
    with pytest.raises(ConfigError) as err:
        settings.normalize(
            {"drives": [{"key": "mobile", "mount": "/移动云盘", "provider": "mobile", "share_default": "auto"}]},
            cfg,
        )
    assert "share_default" in str(err.value) or "分享默认" in str(err.value)


def test_drive_row_exposes_the_default_and_whether_it_is_selectable():
    """页面靠 row.share_both 决定显不显示这一格、靠 row.share_default 回填。"""

    src = (ROOT / "src" / "server" / "pandl" / "web" / "drives_routes.py").read_text(encoding="utf-8")
    assert '"share_both"' in src
    assert '"share_default": drive.share_default' in src

    html = (ROOT / "src" / "web" / "drives.html").read_text(encoding="utf-8")
    assert 'id="cookie-share-default"' in html
    assert "share-both-only" in html
    assert "share_default: shareDefault" in html
