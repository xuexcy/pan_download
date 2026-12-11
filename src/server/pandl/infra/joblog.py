"""每个下载任务一个日志文件：从建立任务开始，把每一步的结果与进展按时间写进去。

它和"系统日志"不是一回事：这里记的是「这个任务都经历了什么」——转存、取直链、提交 aria2、
下载完成、清理云端、删除任务。任务被删掉之后这份日志仍然留在盘上，事后还能翻。

位置：`{logs_dir}/jobs/{job_id}.log`。文件名用 id 不用任务名：任务删了重建会用回同一个名字，id 才是稳定锚点。
"""

from __future__ import annotations

import time
from pathlib import Path

# 日志写不进去绝不能把下载搞挂：磁盘满、目录没权限，都只当这一行没写。
READ_LIMIT = 400_000  # 给接口读的字节上限；一个任务的日志再长也就几十 KB


def job_log_path(logs_dir: str | Path, job_id: str) -> Path:
    return Path(logs_dir) / "jobs" / f"{job_id}.log"


def append(logs_dir: str | Path | None, job_id: str, level: str, message: str) -> None:
    if not logs_dir or not job_id:
        return
    path = job_log_path(logs_dir, job_id)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp}  {level:<5} {message}\n")
    except OSError:
        pass


def read(logs_dir: str | Path | None, job_id: str, *, limit: int = READ_LIMIT) -> str:
    """读回一个任务的日志；没有日志文件就回空串（老任务没有，属正常）。"""

    if not logs_dir or not job_id:
        return ""
    path = job_log_path(logs_dir, job_id)
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if len(data) > limit:
        # 太长的只给尾巴：看日志的人关心的是"最后怎么了"
        data = "…（前面省略）\n".encode() + data[-limit:]
    return data.decode("utf-8", "replace")
