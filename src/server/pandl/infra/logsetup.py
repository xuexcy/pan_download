"""进程自己的日志：一个按天切的文件，超过保留天数由 logging 自己删掉。

和 `joblog.py` 区分清楚：
- `joblog.py`：**每个任务**一份，记这个任务的每一步（建任务、转存、提交、下载完、清云端）。
  任务删了它也留着，不按天清。
- 这里：**进程**这一份，记服务在跑的时候吐出来的行（uvicorn 的访问日志、warn/error、print）。
  按天切、按设置里的天数留，过期自动删。

为什么要接管 stdout：服务一般用 nohup 挂在后台跑，没人看着终端；print 出去的东西
不落到文件里就等于没写。所以这里把 sys.stdout / sys.stderr 换成"写一行就是一条日志"。
"""

from __future__ import annotations

import io
import logging
import logging.handlers
import sys
from pathlib import Path

FILE_NAME = "server.log"
LOGGER_FORMAT = "%(asctime)s  %(levelname)-5s %(name)s: %(message)s"
MARK = "_pandl_daily_file"


class _LineWriter(io.TextIOBase):
    """把 print() 的每一行转成一条日志，落进同一个按天切的文件。"""

    def __init__(self, handler: logging.Handler, level: int = logging.INFO):
        self._handler = handler
        self._level = level
        self._buffer = ""

    def write(self, text: str) -> int:  # noqa: D102 - TextIOBase 约定
        self._buffer += str(text)
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line.strip():
                record = logging.LogRecord("stdout", self._level, "", 0, line, None, None)
                self._handler.handle(record)
        return len(text)

    def flush(self) -> None:  # noqa: D102
        return None

    def writable(self) -> bool:  # noqa: D102
        return True

    def isatty(self) -> bool:  # noqa: D102
        return False


def _file_handler(logs_dir: str | Path, keep_days: int) -> logging.Handler | None:
    try:
        Path(logs_dir).mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.TimedRotatingFileHandler(
            Path(logs_dir) / FILE_NAME,
            when="midnight",
            backupCount=max(int(keep_days or 1), 1),
            encoding="utf-8",
            delay=True,  # 一行都没写就别建空文件
        )
    except OSError:
        return None
    handler.setFormatter(logging.Formatter(LOGGER_FORMAT))
    setattr(handler, MARK, True)
    return handler


def setup(logs_dir: str | Path, keep_days: int = 15) -> Path | None:
    """装好进程日志。返回日志文件路径；目录不可写就返回 None（只影响日志，不影响服务）。"""

    handler = _file_handler(logs_dir, keep_days)
    if handler is None:
        return None
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, MARK, False)]:
        root.removeHandler(old)
        old.close()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    # print() / 未接管的 traceback 也进同一个文件
    sys.stdout = _LineWriter(handler)
    sys.stderr = _LineWriter(handler, logging.WARNING)
    return Path(logs_dir) / FILE_NAME


def uvicorn_config(logs_dir: str | Path, keep_days: int = 15) -> dict:
    """uvicorn 自带的几个 logger 不往上传播，得在这份配置里指到同一个文件。"""

    path = str(Path(logs_dir) / FILE_NAME)
    handler = {
        "class": "logging.handlers.TimedRotatingFileHandler",
        "filename": path,
        "when": "midnight",
        "backupCount": max(int(keep_days or 1), 1),
        "encoding": "utf-8",
        "delay": True,
        "formatter": "plain",
    }
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"plain": {"format": LOGGER_FORMAT}},
        "handlers": {"file": handler},
        "loggers": {
            "uvicorn": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"level": "INFO"},
            "uvicorn.access": {"handlers": ["file"], "level": "INFO", "propagate": False},
        },
    }
