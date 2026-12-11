"""MCP 的两条网页侧接口：设置页的「测试」和「生成 token」。

MCP 本体挂在 `/mcp`（见 `mcp_server.py`），这里只服务设置页那盏灯：

- `POST /api/mcp/test`：在进程里自己走一遍 initialize + tools/list。走的是挂载后的那个
  app（含 token 门），所以「装没装 fastmcp」「token 对不对」「mount 路径通不通」
  「工具注册上了没」一次全验完，不用拿 curl 去试；
- `POST /api/mcp/token`：生成一个够长的 token 填进输入框（保存后才生效）。

没装 fastmcp 时这两个接口照常回话（红灯 + 怎么装），网页其余功能一点不受影响。
"""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter

from ..infra.config import Config
from . import mcp_server
from .common import AppState, stamp


def build_mcp(state: AppState) -> Any | None:
    """造好 MCP 子应用；没装 fastmcp 就返回 None（网页、下载都不受影响）。"""

    try:
        from .mcp_server import build as build_server
    except ImportError:                      # 没装 fastmcp：整个 MCP 不挂
        return None
    try:
        return build_server(state)
    except ImportError:                      # `build()` 里才 import fastmcp，这里也得兜住
        return None


def build(state: AppState, cfg: Config) -> APIRouter:
    router = APIRouter()

    @router.post("/api/mcp/test")
    async def mcp_test() -> dict[str, Any]:
        token = state.cfg.mcp_token
        if not token:
            return stamp(
                {
                    "level": "red",
                    "ok": False,
                    "message": "还没配 token：点「生成」填一个再保存，没 token 时 /mcp 不挂载",
                    "tools": [],
                }
            )
        gate = getattr(state, "mcp_gate", None)
        if gate is None:
            return stamp(
                {
                    "level": "red",
                    "ok": False,
                    "message": "这个进程没装 fastmcp：uv pip install -e '.[mcp]' 后重启服务",
                    "tools": [],
                }
            )
        try:
            tools = await mcp_server.probe(gate, token)
        except PermissionError as exc:
            # 门是通的，是凭据不对：黄灯（跟 OpenList「连上了但 token 不对」一个意思）
            return stamp({"level": "yellow", "ok": False, "message": str(exc), "tools": []})
        except Exception as exc:  # noqa: BLE001 - 自检失败就是红灯，原因原样回给页面
            return stamp(
                {"level": "red", "ok": False, "message": f"不通：{type(exc).__name__}: {exc}", "tools": []}
            )
        return stamp(
            {
                "level": "green",
                "ok": True,
                "message": f"{len(tools)} 个工具可用",
                "tools": tools,
            }
        )

    @router.post("/api/mcp/token")
    async def mcp_token() -> dict[str, Any]:
        """生成一个 token 填进输入框；不落盘，等用户点保存。"""

        return {"token": secrets.token_urlsafe(24), "saved": False}

    return router
