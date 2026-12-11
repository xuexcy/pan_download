
import asyncio
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ..api.openlist_api import OpenListError
from ..infra import auth
from ..infra.config import Config, load_config
from . import (
    auth_qr_routes,
    auth_routes,
    drives_routes,
    health_routes,
    jobs_routes,
    mcp_routes,
    mcp_server,
    netdisk_login_routes,
    pages,
    settings_routes,
)
from .common import WEB_DIR, AppState


class _NoCacheStatic(StaticFiles):
    """静态文件一律让浏览器回源问一次（带 ETag，没改就是 304，几乎不花钱）。

    默认的 StaticFiles 不带 Cache-Control，浏览器会按 Last-Modified 自己猜一个新鲜期：
    改完 CSS/JS 后，这一页刷新时可能还拿着旧的 app.css、那一页已经拿到新的，
    于是同一个顶栏在两个页面上长得不一样（2026-11-25 真踩过：时刻那块宽度对不上）。
    """

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp


def create_app(cfg: Config | None = None) -> FastAPI:
    state = AppState(cfg or load_config())
    # MCP 是可选的（没装 fastmcp 就是 None）：不装它，网页和下载照常跑，只是没有 agent 接口
    mcp = mcp_routes.build_mcp(state)
    mcp_http = mcp_server.http_app(mcp) if mcp is not None else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await state.sync_accounts()
        # 按记录的状态接着跑：只把"取链取到一半"的死行放回待下载
        state.worker.recover()
        # 库里的状态是上次退出那一刻的快照：起来先问一遍 aria2，谁下完了、谁被暂停了都按实际改
        await state.worker.refresh_statuses()
        # 「已转存 / 已删除」两个标记是原子操作的凭据：起来先拿它们跟云端对一次账
        await state.worker.reconcile()
        state.task = asyncio.create_task(state.worker.run())
        # MCP 的 session manager 得在这个 lifespan 里进出：它的生命周期不会自己跑起来，
        # 只 mount 不 enter 的话，第一个请求就报「Task group is not initialized」
        mcp_cm = mcp_http.router.lifespan_context(mcp_http) if mcp_http is not None else None
        if mcp_cm is not None:
            await mcp_cm.__aenter__()
        try:
            yield
        finally:
            if mcp_cm is not None:
                await mcp_cm.__aexit__(None, None, None)
            await state.aclose()

    app = FastAPI(title="pan_download", lifespan=lifespan)
    app.state.pandl = state
    if WEB_DIR.exists():
        app.mount("/static", _NoCacheStatic(directory=str(WEB_DIR)), name="static")
    if mcp_http is not None:
        # /mcp 自带一道 token 门（跟网页访问码是两套凭据），所以它不看 cookie
        # TrimSlash 放最外层：`/mcp` 也要能直达，不能让路由层先 307 到 `/mcp/`
        app.add_middleware(mcp_server.TrimSlash)
        mcp_server.mount(app, state, mcp_http)

    throttle = auth.Throttle()

    AUTH_FREE = {"/login", "/favicon.ico", "/api/auth/state", "/api/auth/login", "/api/auth/logout"}

    @app.middleware("http")
    async def same_origin(request: Request, call_next):

        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin:
                host = request.headers.get("host", "")
                if origin.rstrip("/") != f"{request.url.scheme}://{host}":
                    return JSONResponse(
                        {"detail": "跨站请求被拒绝（Origin 与本服务不同源）"}, status_code=403
                    )
        return await call_next(request)

    @app.middleware("http")
    async def access_gate(request: Request, call_next):
        cfg = state.cfg
        if not cfg.access_code_hash:
            return await call_next(request)
        path = request.url.path
        if path in AUTH_FREE or path.startswith("/static/"):
            return await call_next(request)
        # MCP 有自己的 Bearer token（agent 用的），别拦在访问码后面：客户端不会带 cookie
        if path == "/mcp" or path.startswith("/mcp/"):
            return await call_next(request)
        if auth.valid(cfg.access_secret, request.cookies.get(auth.COOKIE_NAME)):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse({"detail": "需要访问码", "auth_required": True}, status_code=401)
        target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(target)}", status_code=302)

    app.include_router(pages.build())
    app.include_router(auth_routes.build(state, state.cfg, throttle))
    app.include_router(settings_routes.build(state, state.cfg))
    app.include_router(jobs_routes.build(state, state.cfg))
    app.include_router(drives_routes.build(state, state.cfg))
    app.include_router(auth_qr_routes.build(state, state.cfg))
    app.include_router(netdisk_login_routes.build(state, state.cfg))
    app.include_router(health_routes.build(state, state.cfg))
    app.include_router(mcp_routes.build(state, state.cfg))

    @app.exception_handler(OpenListError)
    async def _ol_error(_request, exc: OpenListError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    return app
