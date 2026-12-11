"""进程日志：按天切一个文件，print 也进去，过期天数由 handlers 自己删。

关键点全在这几条：文件在哪、print 有没有进去、切分与保留天数对不对、目录写不了不能把服务带崩。
"""

from __future__ import annotations

import logging
import logging.handlers
import sys

import pytest

from pandl.infra import logsetup
from pandl.infra.config import ConfigError
from pandl.infra.settings import normalize, view

from test_joblog import _make_config


@pytest.fixture
def restore_streams():
    out, err = sys.stdout, sys.stderr
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        yield
    finally:
        sys.stdout, sys.stderr = out, err
        for extra in [h for h in root.handlers if h not in before]:
            root.removeHandler(extra)
            extra.close()


def test_setup_writes_print_and_warnings_into_one_daily_file(tmp_path, restore_streams):

    path = logsetup.setup(tmp_path / "logs", keep_days=3)

    assert path == tmp_path / "logs" / "server.log"
    print("这行来自 print")
    logging.getLogger("pandl.demo").warning("这是一条 warn")
    for handler in logging.getLogger().handlers:
        handler.flush()

    text = path.read_text(encoding="utf-8")
    assert "这行来自 print" in text
    assert "这是一条 warn" in text
    assert "stdout" in text          # print 走的是 stdout 这条 logger
    assert text.splitlines()[0].startswith("20")   # 每行都有时间戳


def test_setup_keeps_one_handler_even_if_called_twice(tmp_path, restore_streams):

    logsetup.setup(tmp_path / "logs", keep_days=3)
    logsetup.setup(tmp_path / "logs", keep_days=3)

    marked = [h for h in logging.getLogger().handlers if getattr(h, logsetup.MARK, False)]
    assert len(marked) == 1


def test_handler_rotates_at_midnight_and_keeps_the_configured_days(tmp_path, restore_streams):

    logsetup.setup(tmp_path / "logs", keep_days=7)

    handler = next(h for h in logging.getLogger().handlers if getattr(h, logsetup.MARK, False))
    assert isinstance(handler, logging.handlers.TimedRotatingFileHandler)
    assert handler.when == "MIDNIGHT"
    assert handler.backupCount == 7


def test_unwritable_logs_dir_is_not_fatal(tmp_path, restore_streams, monkeypatch):
    """日志目录是个文件（或者没权限）：服务照样跑，只是没有日志文件。"""

    fake = tmp_path / "not-a-dir"
    fake.write_text("x", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", sys.stdout)   # 只为了用同一个 fixture 恢复
    out = sys.stdout

    assert logsetup.setup(fake / "logs", keep_days=3) is None
    assert sys.stdout is out      # 装不上就别动 stdout


def test_uvicorn_config_points_its_loggers_at_the_same_file(tmp_path):

    conf = logsetup.uvicorn_config(tmp_path / "logs", keep_days=5)

    handler = conf["handlers"]["file"]
    assert handler["filename"] == str(tmp_path / "logs" / "server.log")
    assert handler["when"] == "midnight"
    assert handler["backupCount"] == 5
    assert conf["loggers"]["uvicorn.access"]["handlers"] == ["file"]
    assert conf["loggers"]["uvicorn"]["propagate"] is False


def test_settings_expose_and_accept_the_keep_days(tmp_path):

    cfg = _make_config(tmp_path)
    assert view(cfg)["logs"] == {"dir": str(cfg.logs_dir), "keep_days": cfg.logs_keep_days}

    assert normalize({"logs": {"keep_days": 7}}, cfg) == {"logs": {"keep_days": 7}}

    with pytest.raises(ConfigError, match="日志保留天数"):
        normalize({"logs": {"keep_days": 0}}, cfg)
    with pytest.raises(ConfigError, match="日志目录不能为空"):
        normalize({"logs": {"dir": "   "}}, cfg)
