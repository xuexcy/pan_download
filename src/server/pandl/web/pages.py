
import re

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse

from .common import WEB_DIR

_STATIC_REF = re.compile(r"/static/([A-Za-z0-9_.-]+)")


def _busted_static(match: re.Match[str]) -> str:
    name = match.group(1)
    try:
        stamp = int((WEB_DIR / name).stat().st_mtime * 1_000_000)
    except OSError:
        return match.group(0)
    return f"/static/{name}?v={stamp}"


def page(name: str) -> HTMLResponse:
    html = (WEB_DIR / name).read_text(encoding="utf-8")
    html = _STATIC_REF.sub(_busted_static, html)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def build() -> APIRouter:
    router = APIRouter()

    @router.get("/login", response_class=HTMLResponse)
    async def login_page() -> HTMLResponse:
        return page("login.html")
    @router.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        return page("index.html")

    @router.get("/drives", response_class=HTMLResponse)
    async def drives_page() -> HTMLResponse:
        return page("drives.html")

    @router.get("/settings", response_class=HTMLResponse)
    async def settings_page() -> HTMLResponse:
        return page("settings.html")

    @router.get("/logs", response_class=HTMLResponse)
    async def logs_page() -> HTMLResponse:
        return page("logs.html")

    @router.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(WEB_DIR / "favicon.ico", media_type="image/x-icon")
    return router
