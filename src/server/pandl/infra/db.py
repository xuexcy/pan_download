"""SQLite 状态库。

只存「池自己的账」：任务、条目、事件。容量与文件真实状态以 OpenList / aria2 为准，
这里的数值随时可以被覆盖，不作为事实来源。
"""

from __future__ import annotations

import os
import posixpath
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from . import joblog

# 条目状态机（单向为主，失败可回到 pending 重试）
STATUS_PENDING = "pending"      # 待调度
STATUS_LINKING = "linking"      # 已取链、正在提交 aria2
STATUS_QUEUED = "queued"        # aria2 已接受，等它开始
STATUS_DOWNLOADING = "downloading"
STATUS_VERIFIED = "verified"    # aria2 报告完成且字节对齐
STATUS_CLEANED = "cleaned"      # 清理完（直读模式无事可做，转存模式删云端副本）
STATUS_RETRY = "retry"         # 等退避后重试
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"     # 早期「取消任务」留下的收尾态；现在只有删除任务前的过渡会写它
STATUS_PAUSED = "paused"        # 用户在单个文件上点了暂停（aria2 那边也是 paused）
STATUS_REMOVED = "removed"      # aria2 里没了（别处删掉 / aria2 重启）；可见、可重试
STATUS_DELETED = "deleted"      # 用户点了逐文件那一行的 ✕：从任务里删掉这一条，界面不再显示
STATUS_SKIPPED = "skipped"      # 挑文件时没勾：压根没进过队列，不是「删」，界面上不标状态

# 云端（网盘上的那份月）处置结果，跟下载状态分开记
CLOUD_KEPT = "kept"        # 留着，不删（默认）
CLOUD_DELETED = "deleted"  # 已经从网盘删掉
CLOUD_FAILED = "failed"    # 试过但删不掉，可以手动重试
CLOUD_DELETING = "deleting"  # 正在删（进程可能倒在中间，重启后要再对一次账）

TRANSFER_PENDING = "pending"  # 正在转存（同上）
TRANSFER_DONE = "done"        # 已经转存过，云端有副本

INFLIGHT_STATUSES = (STATUS_LINKING, STATUS_QUEUED, STATUS_DOWNLOADING)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  drive TEXT NOT NULL,
  mount TEXT NOT NULL,
  subpath TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL,
  status TEXT NOT NULL,
  aria2 TEXT NOT NULL DEFAULT '',
  paused INTEGER NOT NULL DEFAULT 0,
  await_pick INTEGER NOT NULL DEFAULT 0,
  delete_after TEXT NOT NULL DEFAULT '',
  share_id TEXT NOT NULL DEFAULT '',
  share_pwd TEXT NOT NULL DEFAULT '',
  share_url TEXT NOT NULL DEFAULT '',
  share_root_fid TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  transfer_fid TEXT NOT NULL DEFAULT '',
  link_mode TEXT NOT NULL DEFAULT '',
  share_files TEXT NOT NULL DEFAULT '[]',
  note TEXT NOT NULL DEFAULT '',
  configured_at REAL NOT NULL DEFAULT 0,
  transfer INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  name TEXT NOT NULL,
  size INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  gid TEXT NOT NULL DEFAULT '',
  aria2 TEXT NOT NULL DEFAULT '',
  via TEXT NOT NULL DEFAULT '',
  speed INTEGER NOT NULL DEFAULT 0,
  conn INTEGER NOT NULL DEFAULT 0,
  cloud_state TEXT NOT NULL DEFAULT '',
  cloud_path TEXT NOT NULL DEFAULT '',
  cloud_fid TEXT NOT NULL DEFAULT '',
  transfer_state TEXT NOT NULL DEFAULT '',
  overflow INTEGER NOT NULL DEFAULT 0,
  queue_seq INTEGER NOT NULL DEFAULT 0,
  share_fid TEXT NOT NULL DEFAULT '',
  share_token TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try_at REAL NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  url_host TEXT NOT NULL DEFAULT '',
  total INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_job ON entries(job_id);
CREATE INDEX IF NOT EXISTS idx_entries_status ON entries(status);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  level TEXT NOT NULL,
  job_id TEXT NOT NULL DEFAULT '',
  entry_id TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id);
CREATE INDEX IF NOT EXISTS idx_events_level ON events(level);
"""

JOB_FIELDS = (
    "drive", "mount", "subpath", "name", "status", "aria2", "paused", "await_pick", "delete_after",
    "share_id", "share_pwd", "share_url", "share_root_fid", "provider", "transfer_fid",
    "link_mode", "share_files", "note", "configured_at", "transfer",
)
ENTRY_FIELDS = (
    "status", "gid", "aria2", "via", "cloud_state", "cloud_path", "speed", "conn", "cloud_fid",
    "transfer_state", "overflow", "share_fid", "share_token", "attempts", "next_try_at", "error",
    "url_host", "total", "done", "size",
)

# 老库补列：CREATE TABLE IF NOT EXISTS 不会给已有表加列，这里按需 ALTER
MIGRATIONS = {
    "jobs": {
        "aria2": "TEXT NOT NULL DEFAULT ''",
        "await_pick": "INTEGER NOT NULL DEFAULT 0",
        "delete_after": "TEXT NOT NULL DEFAULT ''",
        "share_id": "TEXT NOT NULL DEFAULT ''",
        "share_pwd": "TEXT NOT NULL DEFAULT ''",
        "share_url": "TEXT NOT NULL DEFAULT ''",
        "share_root_fid": "TEXT NOT NULL DEFAULT ''",
        "provider": "TEXT NOT NULL DEFAULT ''",
        "transfer_fid": "TEXT NOT NULL DEFAULT ''",
        "link_mode": "TEXT NOT NULL DEFAULT ''",
        "share_files": "TEXT NOT NULL DEFAULT '[]'",
        "configured_at": "REAL NOT NULL DEFAULT 0",
        "transfer": "INTEGER NOT NULL DEFAULT 0",
    },
    "entries": {
        "via": "TEXT NOT NULL DEFAULT ''",
        "speed": "INTEGER NOT NULL DEFAULT 0",
        "conn": "INTEGER NOT NULL DEFAULT 0",
        "cloud_state": "TEXT NOT NULL DEFAULT ''",
        "cloud_path": "TEXT NOT NULL DEFAULT ''",
        "cloud_fid": "TEXT NOT NULL DEFAULT ''",
        "transfer_state": "TEXT NOT NULL DEFAULT ''",
        "overflow": "INTEGER NOT NULL DEFAULT 0",
        "queue_seq": "INTEGER NOT NULL DEFAULT 0",
        "share_fid": "TEXT NOT NULL DEFAULT ''",
        "share_token": "TEXT NOT NULL DEFAULT ''",
    },
}


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class Store:
    def __init__(self, path: str | Path, *, logs_dir: str | Path | None = None):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # 每个任务一份日志文件（见 infra/joblog.py）；不传就只记数据库里的事件
        self._logs_dir = logs_dir
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # 库里存着分享提取码和临时票据（不是我们的密码，但拿到的人能进那个分享）：
        # 只给自己读写，别让同机的其它账号顺手 cat 出来。改不动就算了，不能让服务起不来。
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """给老库补上后加的列，再修一次历史数据（幂等）。"""

        added: dict[str, set[str]] = {}
        for table, columns in MIGRATIONS.items():
            have = {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in columns.items():
                if name not in have:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                    added.setdefault(table, set()).add(name)

        # 加列那一刻的老任务都是「已经在下」的，不能让它们因为新加的闸门停住：
        # 用建任务时间补上记号；分享任务本来就是转存那种。
        if "configured_at" in added.get("jobs", set()):
            self._conn.execute("UPDATE jobs SET configured_at = created_at WHERE configured_at = 0")
            self._conn.execute("UPDATE jobs SET transfer = 1 WHERE share_id != '' AND transfer = 0")
        self._conn.execute(
            "UPDATE jobs SET configured_at = created_at WHERE configured_at = 0 AND ("
            " status != 'pending' OR EXISTS (SELECT 1 FROM entries"
            " WHERE entries.job_id = jobs.id AND entries.gid != ''))"
        )
        self._conn.execute(
            "UPDATE jobs SET transfer = 1 WHERE share_id != '' AND transfer = 0"
            " AND configured_at > 0"
        )

        # 老库里「挑文件时没勾」和逐行 ✕ 都写的是 deleted，界面只能一律叫「已删」。
        # 没勾的现在有 skipped 这个专门的状态，开库时顺手把老数据分一次：✕ 每次都会留
        # 一条「删掉这一行：…」（带 entry_id），挑文件丢弃只记一条汇总事件。改完的数据
        # 不再匹配，所以这条 UPDATE 幂等，每次启动跑一遍也不花什么时间。
        self._conn.execute(
            "UPDATE entries SET status=? WHERE status=? AND id NOT IN ("
            " SELECT entry_id FROM events WHERE entry_id != '' AND message LIKE '删掉这一行%')",
            (STATUS_SKIPPED, STATUS_DELETED),
        )

        # 队列序号（账号队列的 FIFO 依据）：老库补列时按入库顺序铺一遍。
        # 之后每批入库都从 MAX(queue_seq)+1 往后发，见 _next_seq()。
        self._conn.execute("UPDATE entries SET queue_seq = rowid WHERE queue_seq = 0")

    def set_logs_dir(self, logs_dir: str | Path | None) -> None:
        """跟数据库一样，日志目录也要能跟着设置热切换（网页里改完设置不必重启）。"""

        self._logs_dir = logs_dir

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- jobs ---------------------------------------------------------
    def create_job(
        self, *, drive: str, mount: str, subpath: str, name: str, aria2: str = "",
        delete_after: str = "", share_id: str = "", share_pwd: str = "", share_url: str = "",
        share_root_fid: str = "", provider: str = "", await_pick: bool = False,
        link_mode: str = "", share_files: str = "[]",
        configured_at: float | None = None, transfer: bool = False,
    ) -> str:
        """新建一条任务。

        `await_pick=True`（新建任务表单走这条路）：条目先登记好，但**不下载**——任务挂着
        `paused=1` 等用户在右侧详情里勾完文件，`POST /api/jobs/{id}/pick` 才放行。
        用 paused 挡而不是另造状态：调度器本来就跳过 paused 的任务，只是这里要记得
        `await_pick` 和它成对清掉，否则用户点「继续」会把没勾的文件一起下。
        """
        job_id = new_id()
        now = time.time()
        picked = 1 if await_pick else 0
        with self._lock:
            self._conn.execute(
                "INSERT INTO jobs (id, drive, mount, subpath, name, status, aria2, paused,"
                " await_pick, delete_after, share_id, share_pwd, share_url, share_root_fid,"
                " provider, link_mode, share_files, configured_at, transfer, created_at,"
                " updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id, drive, mount, subpath, name, "pending", aria2, picked,
                    picked, delete_after, share_id, share_pwd, share_url, share_root_fid,
                    provider, link_mode, share_files,
                    now if configured_at is None else float(configured_at),
                    1 if transfer else 0, now, now,
                ),
            )
            self._conn.commit()
        # 任务的第一个动作就落进它自己的日志文件：从建立任务开始，一条都不缺
        detail = f"{drive} {subpath or '根目录'}" if not share_id else f"分享 {share_id} → 转存"
        joblog.append(self._logs_dir, job_id, "info", f"建立任务：{name}（{detail}）")
        return job_id

    def setup_job(self, job_id: str, *, link_mode: str, aria2: str, transfer: bool) -> None:
        """把「怎么下」定下来：下载链接提供方、是否转存、交给哪套 aria2，并打上已配置的记号。

        记号只有这一个：`configured_at > 0` 就表示用户已经确认过，调度与勾选都放行；
        没确认的任务挂着不动。界面锁定只是不给出入口，这里才是真正拦住它的地方。
        """

        self.update_job(
            job_id,
            link_mode=link_mode,
            aria2=aria2,
            transfer=1 if transfer else 0,
            configured_at=time.time(),
        )

    def _next_seq(self) -> int:
        """账号队列的入队序号：全局单调，不按账号分（跨账号比大小没意义，但省一张表）。"""

        row = self._conn.execute("SELECT COALESCE(MAX(queue_seq), 0) FROM entries").fetchone()
        return int(row[0])

    def add_share_entries(self, job_id: str, files: Iterable[dict[str, Any]]) -> int:
        """分享任务的条目：每行还要记住它在分享里的文件号和票据（转存时要用）。"""

        now = time.time()
        items = [
            (
                new_id(), job_id, str(f["rel_path"]), str(f["name"]), int(f.get("size") or 0),
                STATUS_PENDING, str(f.get("share_fid") or ""), str(f.get("share_token") or ""),
                now, now,
            )
            for f in files
        ]
        if not items:
            return 0
        # 入队序号按「目录 / 文件名」发：账号队列的严格 FIFO 靠它，跟勾选顺序无关
        items.sort(key=lambda row: (posixpath.dirname(row[2]), row[2]))
        with self._lock:
            base = self._next_seq()
            rows = [(*row, base + i) for i, row in enumerate(items, start=1)]
            self._conn.executemany(
                "INSERT INTO entries (id, job_id, rel_path, name, size, status, share_fid,"
                " share_token, created_at, updated_at, queue_seq) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            self._conn.commit()
        return len(items)

    def add_entries(self, job_id: str, files: Iterable[tuple[str, str, int]]) -> int:
        """files: (rel_path, name, size)，或带分享信息的 dict（见 add_share_entries）。"""
        now = time.time()
        items = [
            (new_id(), job_id, rel, name, int(size), STATUS_PENDING, now, now)
            for rel, name, size in files
        ]
        if not items:
            return 0
        items.sort(key=lambda row: (posixpath.dirname(row[2]), row[2]))
        with self._lock:
            base = self._next_seq()
            rows = [(*row, base + i) for i, row in enumerate(items, start=1)]
            self._conn.executemany(
                "INSERT INTO entries (id, job_id, rel_path, name, size, status, created_at, updated_at,"
                " queue_seq) VALUES (?,?,?,?,?,?,?,?,?)",
                rows,
            )
            self._conn.commit()
        return len(items)

    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def list_jobs(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def update_job(self, job_id: str, **fields: Any) -> None:
        unknown = set(fields) - set(JOB_FIELDS)
        if unknown:
            raise ValueError(f"unknown job fields: {unknown}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._conn.execute(
                f"UPDATE jobs SET {sets}, updated_at=? WHERE id=?",
                (*fields.values(), time.time(), job_id),
            )
            self._conn.commit()

    # ---- entries ------------------------------------------------------
    def get_entry(self, entry_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
        return dict(row) if row else None

    def list_entries(
        self, job_id: str | None = None, statuses: tuple[str, ...] | None = None, *, order: str = "",
    ) -> list[dict]:
        """order="queue" 按入队序号（账号队列的 FIFO），否则按入库顺序。"""

        sql = "SELECT * FROM entries"
        where: list[str] = []
        args: list[Any] = []
        if job_id:
            where.append("job_id=?")
            args.append(job_id)
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args.extend(statuses)
        if where:
            sql += " WHERE " + " AND ".join(where)
        # 默认顺序不是下载顺序：界面用 ordering.in_path_order() 按目录/文件名排。
        # 库只保证「稳定 + 看得懂」：入库序（created_at 同秒时用 rowid 兜底，id 是随机串排不了）。
        # order="queue" 时按入队序号，账号队列靠它做严格 FIFO。
        sql += " ORDER BY queue_seq, rowid" if order == "queue" else " ORDER BY created_at, rowid"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def update_entry(self, entry_id: str, **fields: Any) -> None:
        unknown = set(fields) - set(ENTRY_FIELDS)
        if unknown:
            raise ValueError(f"unknown entry fields: {unknown}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._conn.execute(
                f"UPDATE entries SET {sets}, updated_at=? WHERE id=?",
                (*fields.values(), time.time(), entry_id),
            )
            self._conn.commit()

    def drop_entries(self, entry_ids: Iterable[str]) -> int:
        """把没被选中的条目一次性标成 skipped（不再进调度，也不算下载进度）。

        只是「这次没勾」，不是「删」：不写事件、界面不标状态，勾上还能加回队列。
        几百上千行时一条 UPDATE 干了，别开几百个事务。
        """
        ids = [str(eid) for eid in entry_ids]
        if not ids:
            return 0
        now = time.time()
        with self._lock:
            self._conn.executemany(
                "UPDATE entries SET status=?, updated_at=? WHERE id=?",
                [(STATUS_SKIPPED, now, eid) for eid in ids],
            )
            self._conn.commit()
        return len(ids)

    def job_summary(self, job_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) c FROM entries WHERE job_id=? GROUP BY status", (job_id,)
            ).fetchall()
        return {r["status"]: r["c"] for r in rows}

    # ---- events -------------------------------------------------------
    def rename_aria2(self, old: str, new: str) -> int:
        """把历史条目记住的套件名从旧改成新（改名后老任务还能找到自己那套 aria2）。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE entries SET aria2 = ? WHERE aria2 = ?", (new, old)
            )
            self._conn.commit()
            return cur.rowcount

    def delete_job(self, job_id: str) -> int:
        with self._lock:
            count = self._conn.execute("SELECT COUNT(*) AS n FROM entries WHERE job_id = ?", (job_id,)).fetchone()["n"]
            self._conn.execute("DELETE FROM entries WHERE job_id = ?", (job_id,))
            self._conn.execute("DELETE FROM events WHERE job_id = ?", (job_id,))
            self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            self._conn.commit()
            return int(count)

    def event(self, level: str, message: str, *, job_id: str = "", entry_id: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, level, job_id, entry_id, message) VALUES (?,?,?,?,?)",
                (time.time(), level, job_id, entry_id, message),
            )
            self._conn.commit()
        # 和数据库里那条事件一起写进任务的日志文件；job_id 为空（全局事件）就不写
        joblog.append(self._logs_dir, job_id, level, message)

    def list_events(
        self, limit: int = 100, *, job_id: str = "", level: str = ""
    ) -> list[dict]:
        """按时间倒序取事件。job_id / level 传空串表示不过滤。

        顺带 LEFT JOIN 出任务名：记录页要显示这条事件属于哪个任务，
        任务可能已被删掉，所以是 LEFT JOIN 而不是 INNER。
        """
        where: list[str] = []
        args: list[Any] = []
        if job_id:
            where.append("e.job_id = ?")
            args.append(job_id)
        if level:
            where.append("e.level = ?")
            args.append(level)
        sql = (
            "SELECT e.*, COALESCE(j.name, '') AS job_name FROM events e "
            "LEFT JOIN jobs j ON j.id = e.job_id"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY e.id DESC LIMIT ?"
        args.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def event_counts(self, *, job_id: str = "") -> dict[str, int]:
        """按级别统计条数，给记录页的筛选标签显示数字用。"""
        sql = "SELECT level, COUNT(*) c FROM events"
        args: list[Any] = []
        if job_id:
            sql += " WHERE job_id = ?"
            args.append(job_id)
        sql += " GROUP BY level"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return {r["level"]: r["c"] for r in rows}
