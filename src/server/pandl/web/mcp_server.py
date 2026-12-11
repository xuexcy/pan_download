"""MCP 入口：让 agent 用一个链接把网盘上的东西下下来。

内嵌在同一个进程里（挂在 `/mcp`），不另起服务：任务库、worker、各家账号都在这份
`AppState` 上。另起一个进程就得再开一次 SQLite、再抢一遍 aria2 的队列，还得同步两份
配置，不如多挂一个路由。

几条踩过的坑：

- **工具一律 `async def`**：worker 和各家客户端都是 async，fastmcp 默认把同步函数丢进
  线程池，在那边 `await` 一下就是 `RuntimeError: no running event loop`。
- **`http_app(path="/")`**：它自己会被 mount 到 `/mcp`，路径再写成 `/mcp` 就变成 `/mcp/mcp`。
- **`stateless_http=True`**：这些工具没有会话状态，服务重启不该让客户端手里的
  `mcp-session-id` 全部作废，也省掉「先 initialize 再带 session 头」这一串。
- **token 自己校验**：`TokenGate` 按请求读 `state.cfg.mcp_token`，改完设置立刻生效，
  也不用把 fastmcp 的 auth provider 焊死在一个静态 token 上。
"""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any

from fastapi import HTTPException

from ..api import providers
from ..infra import db, joblog, text
from ..infra.config import Config
from .common import AppState, free_name, job_name
from .submit import (
    SubmitError,
    job_row,
    list_share,
    submit_path,
    submit_share,
)

log = logging.getLogger("pandl.mcp")

# 失败明细一次最多回多少条：够看出「为什么挂」，不至于把几千条错误塞进模型上下文
MAX_FAILURES = 100
# 任务列表一次最多回多少条
MAX_LIST = 100

INSTRUCTIONS = """\
把网盘上的东西交给本机的 aria2 下载。

- `submit_download`：分享链接（夸克 / 阿里云盘 / 天翼云盘 / 移动云盘）或一块挂载里的路径。
  `path` 提交时 `delete_after=true` 表示下完把网盘上那份原件删掉。
  不确定分享里有什么，先调 `share_files` 看清单，再带上 `paths` 只下想要的几个。
  不传 `paths` 就是整个分享全下。
- `job_status`：一条任务下到哪儿了（按字节算进度）；不传 job_id 就列全部任务。
- `list_downloads`：最近的任务一览。
- `job_failures`：哪些文件失败了、报的什么错。
- `job_log`：一条任务自己的日志（转存、取链、提交 aria2 的每一步），查「为什么慢/为什么挂」用。
- `control_job`：暂停 / 继续 / 重试失败 / 补删云端 / 删除。

同一个分享重复提交不会建两条任务：新挑的文件会补进那条还没跑完的任务里。
工具都返回 `{ok: true, ...}` 或 `{ok: false, error_code, message, hint}`；
`hint` 是给人看的下一步建议，照着做通常就能通。
"""


# ---------------------------------------------------------------- 错误 → 结果


def _err(code: str, message: str, hint: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "error_code": code, "message": message}
    if hint:
        out["hint"] = hint
    return out


async def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """跑一件 submit/查询，把各种异常收敛成 `{ok: false, ...}`。

    工具面上抛 traceback 对 agent 没有信息量；把「为什么」说清楚，它才能自己改参数重试。
    """

    try:
        return await fn(*args, **kwargs)
    except SubmitError as exc:
        return exc.as_dict()
    except HTTPException as exc:  # 路由层那套规矩被复用时会冒出来
        return _err("refused", str(exc.detail))
    except LookupError as exc:
        return _err("not_found", str(exc))
    except ValueError as exc:
        return _err("bad_request", str(exc))
    except Exception as exc:  # noqa: BLE001 - 兜底：别让一条工具调用把连接打崩
        log.exception("MCP 工具出错")
        return _err(
            "internal",
            f"{type(exc).__name__}: {exc}",
            "看服务端日志（设置页「日志」，或 .agent 里起的那个终端）",
        )


def _job_or_404(state: AppState, job_id: str) -> dict[str, Any]:
    job = state.store.get_job((job_id or "").strip())
    if not job:
        raise SubmitError(
            "job_not_found",
            f"没有这个任务：{job_id!r}",
            "用 list_downloads 看看现在有哪些 job_id",
        )
    return job


# ---------------------------------------------------------------- 工具


def build(state: AppState) -> Any:
    """造一个挂好工具的 FastMCP 实例（调用方负责 mount 与 lifespan）。"""

    from fastmcp import FastMCP

    mcp = FastMCP("pan-download", instructions=INSTRUCTIONS)

    @mcp.tool()
    async def submit_download(
        share_url: str = "",
        path: str = "",
        share_pwd: str = "",
        paths: list[str] | None = None,
        name: str = "",
        transfer: bool | None = None,
        aria2: str = "",
        delete_after: bool = False,
    ) -> dict:
        """建一条下载任务：要么给分享链接，要么给 OpenList 挂载里的路径。

        share_url 和 path 二选一。分享可以是夸克 / 阿里云盘 / 天翼云盘 / 移动云盘的链接
        （带提取码的用 share_pwd）。paths 只下分享里的这几个路径（目录也行，写目录就把这层
        下面全带上），不传就是整个分享。name 是任务名（同时是本机落盘目录名，不传会从分享
        标题派生）。transfer 只在「先转存还是直接取链」两条路都通的网盘上有效，不传按厂商
        默认。aria2 指定用哪套下载器配置，不传用默认那套。delete_after 只对 path（挂载里的
        路径）有意义：true = 下完把网盘上那份原件删掉（跟网页上那个勾一个意思）；分享不适用，
        转存副本本来就是下完即删。
        """

        if (share_url or "").strip():
            return await _call(
                submit_share,
                state,
                share_url=share_url,
                share_pwd=share_pwd,
                paths=paths,
                name=name,
                transfer=transfer,
                aria2=aria2,
            )
        if (path or "").strip():
            return await _call(
                submit_path,
                state,
                path=path,
                name=name,
                aria2=aria2,
                delete_after="cloud" if delete_after else "",
            )
        return _err(
            "source_required",
            "要么给 share_url（分享链接），要么给 path（网盘挂载里的路径）",
        )

    @mcp.tool()
    async def share_files(
        share_url: str, share_pwd: str = "", path: str = "", limit: int = 300
    ) -> dict:
        """只读：看这条分享里有哪些文件（先看再挑，避免整条分享全下）。

        `path` 只回这一层下面的东西；`limit` 是条数上限（默认 300）。返回里
        `files[].path` 就是 `submit_download(paths=[...])` 要用的写法。
        """

        return await _call(
            list_share, state, share_url=share_url, share_pwd=share_pwd, path=path, limit=limit
        )

    @mcp.tool()
    async def job_status(job_id: str = "") -> dict:
        """看下载进度。给了 job_id 就回这一条的明细（含每个文件的状态），否则列全部任务。"""

        return await _call(_status, job_id)

    async def _status(job_id: str) -> dict:
        if (job_id or "").strip():
            job = _job_or_404(state, job_id)
            out = job_row(state, job)
            entries = state.store.list_entries(job_id=job["id"])
            out["entries"] = [
                {
                    "path": entry["rel_path"],
                    "status": entry["status"],
                    "bytes": int(entry.get("size") or 0),
                    "done": int(entry.get("done") or 0),
                    "attempts": int(entry.get("attempts") or 0),
                    # 哪个文件交给谁的：一个任务可以逐文件换套件/换取链方式
                    "aria2": entry.get("aria2") or job.get("aria2") or state.cfg.default_aria2,
                    "via": entry.get("via") or "",
                    "cloud": entry.get("cloud_state") or "",
                    "error": entry.get("error") or "",
                }
                for entry in entries[:MAX_LIST]
            ]
            out["entries_truncated"] = len(entries) > MAX_LIST
            return {"ok": True, **out}

        jobs = state.store.list_jobs()[:MAX_LIST]
        return {
            "ok": True,
            "count": len(jobs),
            "jobs": [job_row(state, job) for job in jobs],
        }

    @mcp.tool()
    async def list_downloads() -> dict:
        """最近的任务一览（按建立时间倒序），比 job_status 少一些明细。"""

        jobs = state.store.list_jobs()[:MAX_LIST]
        rows = []
        for job in jobs:
            row = job_row(state, job)
            row.pop("counts", None)
            rows.append(row)
        return {"ok": True, "count": len(rows), "jobs": rows}

    @mcp.tool()
    async def job_failures(job_id: str = "") -> dict:
        """哪些文件没下成、为什么（给了 job_id 只看这条任务）。"""

        return await _call(_failures, job_id)

    async def _failures(job_id: str) -> dict:
        jobs = [_job_or_404(state, job_id)] if (job_id or "").strip() else state.store.list_jobs()
        rows: list[dict[str, Any]] = []
        for job in jobs:
            failed = state.store.list_entries(job_id=job["id"], statuses=(db.STATUS_FAILED,))
            for entry in failed:
                rows.append(
                    {
                        "job_id": job["id"],
                        "job_name": job.get("name", ""),
                        "path": entry["rel_path"],
                        "attempts": int(entry.get("attempts") or 0),
                        "error": entry.get("error") or "",
                        "aria2": entry.get("aria2") or job.get("aria2") or "",
                    }
                )
        return {
            "ok": True,
            "count": len(rows),
            "shown": min(len(rows), MAX_FAILURES),
            "truncated": len(rows) > MAX_FAILURES,
            "failures": rows[:MAX_FAILURES],
            "hint": "确认原因后可以用 control_job(action=\"retry_failed\") 重试整条任务",
        }

    @mcp.tool()
    async def job_log(job_id: str, tail: int = 120) -> dict:
        """看一条任务自己的日志（从建立任务开始，每一步做了什么）。

        失败原因在 `job_failures` 里只是一句报错；要看清「转存了吗、取链用的哪条路、提交 aria2
        时对方怎么回的」，就看这份。`tail` 是只取末尾多少行（默认 120），任务删了日志还在。
        """

        return await _call(_log, job_id, tail)

    async def _log(job_id: str, tail: int) -> dict:
        job = _job_or_404(state, job_id)
        text_all = joblog.read(state.cfg.logs_dir, job["id"])
        lines = text_all.splitlines()
        keep = max(1, min(int(tail or 120), 2000))
        shown = lines[-keep:]
        return {
            "ok": True,
            "job_id": job["id"],
            "name": job.get("name", ""),
            "path": str(joblog.job_log_path(state.cfg.logs_dir, job["id"])),
            "lines": len(lines),
            "shown": len(shown),
            "truncated": len(shown) < len(lines),
            "text": "\n".join(shown),
        }

    @mcp.tool()
    async def control_job(job_id: str, action: str = "status") -> dict:
        """管一条任务：action 是 pause / resume / retry_failed / cleanup_cloud / delete（默认只回报状态）。"""

        act = (action or "status").strip().lower()
        try:
            job = _job_or_404(state, job_id)
        except SubmitError as exc:
            return exc.as_dict()

        if act in ("status", "info"):
            return {"ok": True, **job_row(state, job)}

        if act == "pause":
            if job["status"] in ("completed", "cancelled"):
                return _err("job_done", "这个任务已经结束了，没有可暂停的", "用 job_status 看它的结果")
            await _call(_pause, state, job_id)
            return {"ok": True, "job_id": job_id, "action": "pause"}

        if act == "resume":
            await _call(_resume, state, job_id)
            return {"ok": True, "job_id": job_id, "action": "resume"}

        if act in ("retry_failed", "retry"):
            entries = state.store.list_entries(job_id=job_id, statuses=(db.STATUS_FAILED,))
            for entry in entries:
                state.store.update_entry(
                    entry["id"], status=db.STATUS_PENDING, attempts=0, next_try_at=0, error=""
                )
            if entries:
                state.store.update_job(job_id, status="running", paused=0)
            return {"ok": True, "job_id": job_id, "action": "retry_failed", "retried": len(entries)}

        if act in ("cleanup_cloud", "cleanup"):
            try:
                out = await state.worker.cleanup_cloud(job_id)
            except LookupError as exc:
                return _err("job_not_found", str(exc))
            except Exception as exc:  # noqa: BLE001 - 网盘侧出错就照实说
                return _err("cloud_not_clean", f"{type(exc).__name__}: {exc}", "去网页上点「补删云端」看看详情")
            return {"ok": True, "job_id": job_id, "action": "cleanup_cloud", **out}

        if act in ("delete", "cancel", "purge"):
            try:
                out = await state.worker.purge_job(job_id)
            except Exception as exc:  # CloudNotClean 之类：给一句能照做的
                return _err(
                    "cloud_not_clean",
                    str(exc),
                    "云端副本没删干净，任务先留着；在网页上点「删除任务」并勾选强制删除",
                )
            return {"ok": True, "job_id": job_id, "action": "delete", **out}

        return _err(
            "unknown_action",
            f"不认识的动作：{action!r}",
            "可用：pause / resume / retry_failed / cleanup_cloud / delete / status",
        )

    return mcp


async def _pause(state: AppState, job_id: str) -> None:
    from ..pool.pipeline import pause_job

    await pause_job(state.worker, job_id)


async def _resume(state: AppState, job_id: str) -> None:
    from ..pool.pipeline import resume_job

    job = state.store.get_job(job_id) or {}
    if job.get("await_pick"):
        # 还没挑文件的任务「继续」= 全都要（跟网页那个按钮一个意思）
        state.store.update_job(job_id, await_pick=0, paused=0)
        state.store.event("info", "没挑文件，整个任务全部下载", job_id=job_id)
        return
    if not job.get("paused"):
        raise ValueError("这个任务没有在暂停状态")
    await resume_job(state.worker, job_id)


# ---------------------------------------------------------------- 挂载入口


class TrimSlash:
    """客户端地址写 `/mcp`（不带尾巴斜杠）时别回 307。

    Starlette 的 `Mount("/mcp")` 只认 `/mcp/...`，`/mcp` 会先被路由层 307 到 `/mcp/`。
    多数 MCP 客户端建连时不跟 POST 的重定向，看到 307 就当连不上——所以在这里把路径补成
    `/mcp/` 再往下交，两种写法都能用，文档里也就不用逼着人记那个斜杠。
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
        await self.app(scope, receive, send)


class TokenGate:
    """`/mcp` 的门：按请求读 `state.cfg.mcp_token`，没配就整个地址不存在。

    它跟网页的访问码是两套凭据：访问码管人，token 管 agent。所以这里**不**看 cookie，
    也不让 token 当访问码用（反过来也一样）。
    """

    def __init__(self, app: Any, state: AppState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        token = self.state.cfg.mcp_token
        if not token:
            await _reply(
                send,
                404,
                {"error": "mcp_disabled", "message": "没配 MCP token：设置页「MCP」里生成一个并保存"},
            )
            return

        given = ""
        for key, value in scope.get("headers") or ():
            if key == b"authorization":
                text_ = value.decode("latin-1").strip()
                if text_.lower().startswith("bearer "):
                    given = text_[7:].strip()
                break
        if not given or not secrets.compare_digest(given, token):
            await _reply(
                send,
                401,
                {"error": "invalid_token", "message": "Authorization: Bearer <token> 不对"},
                extra_headers=[(b"www-authenticate", b'Bearer realm="pan-download"')],
            )
            return

        await self.app(scope, receive, send)


async def _reply(
    send: Any, status: int, body: dict[str, Any], *, extra_headers: list[tuple[bytes, bytes]] | None = None
) -> None:
    payload = json.dumps(body, ensure_ascii=False).encode()
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(payload)).encode()),
        *[item for item in (extra_headers or ()) if item[0] != b"content-length"],
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})


# ---------------------------------------------------------------- 自检


async def probe(gate: Any, token: str, *, timeout: float = 10.0) -> list[str]:
    """在进程里自己走一遍 MCP 协议：initialize + tools/list，把工具名带回来。

    走的是挂载后的那个 app（含 TokenGate），所以「token 对不对」「mount 路径通不通」
    「工具注册上了没」这三件事一次全验了。设置页的红黄绿灯用它。
    """

    import httpx

    headers = {
        "authorization": f"Bearer {token}",
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    transport = httpx.ASGITransport(app=gate)
    async with httpx.AsyncClient(transport=transport, base_url="http://pandl.local", timeout=timeout) as client:
        init = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pandl-selftest", "version": "1"},
            },
        }
        first = await client.post("/", headers=headers, json=init)
        if first.status_code == 401:
            raise PermissionError("token 校验没通过（401）：保存的 token 跟请求里的不一致")
        if first.status_code != 200:
            raise RuntimeError(f"initialize 回了 {first.status_code}：{first.text[:200]}")

        session = first.headers.get("mcp-session-id", "")
        if session:
            headers["mcp-session-id"] = session
            await client.post(
                "/",
                headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )

        listed = await client.post(
            "/",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        if listed.status_code != 200:
            raise RuntimeError(f"tools/list 回了 {listed.status_code}：{listed.text[:200]}")
        data = _rpc_json(listed)
        names = [str(item.get("name") or "") for item in (data.get("result", {}).get("tools") or [])]
        if not names:
            raise RuntimeError("tools/list 是空的：工具没注册上")
        return names


def _rpc_json(response: Any) -> dict[str, Any]:
    """JSON-RPC 的响应：开了 json_response 就是 JSON，否则可能是 SSE 流。"""

    body = response.text.strip()
    if not body:
        return {}
    if body.startswith("{"):
        return json.loads(body)
    data_lines = [
        line[5:].strip() for line in body.splitlines() if line.startswith("data:") and line[5:].strip()
    ]
    if not data_lines:
        raise RuntimeError(f"看不懂的响应：{body[:200]}")
    return json.loads(data_lines[-1])


def http_app(mcp: Any) -> Any:
    """MCP 的 ASGI 子应用（Starlette）。lifespan 要在这个对象上进，不在 FastMCP 上。

    `path="/"` 是必须的：fastmcp 拿到的路径会再拼上 mount 前缀，写 `/mcp` 就成了 `/mcp/mcp`。
    `stateless_http=True`：工具没有会话状态，服务重启不该作废客户端手里的 session id。
    """

    return mcp.http_app(path="/", transport="streamable-http", stateless_http=True)


def mount(app: Any, state: AppState, inner: Any) -> TokenGate:
    """把 MCP 子应用挂到 `/mcp`，外面套一道 token 门。"""

    gate = TokenGate(inner, state)
    app.mount("/mcp", gate)
    state.mcp_gate = gate
    return gate
