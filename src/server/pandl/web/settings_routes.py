
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import JSONResponse

from ..infra import settings
from ..infra.config import Config, ConfigError, build_config, load_config
from .common import AppState, issue_cookie


def build(state: AppState, cfg: Config) -> APIRouter:
    router = APIRouter()

    @router.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return settings.view(state.cfg)

    @router.put("/api/config")
    async def put_config(body: dict[str, Any]) -> Response:
        try:
            patch = settings.normalize(body, state.cfg)
            if not patch:
                return JSONResponse({"ok": True, "changed": False, "config": settings.view(state.cfg)})
            new_cfg = build_config(settings.candidate_raw(patch))
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        renames = settings.aria2_renames(
            (body.get("aria2") or {}).get("profiles"), state.cfg
        )
        settings.save_patch(patch)
        state.rebuild(new_cfg)
        moves = []
        for old_name, new_name in renames:
            moved = state.store.rename_aria2(old_name, new_name)
            moves.append(f"「{old_name}」→「{new_name}」，{moved} 条历史记录跟随")
        note = f"设置已保存并生效；aria2 套件改名 {'；'.join(moves)}" if moves else "设置已保存并生效"
        if (patch.get("access") or {}).get("code_hash"):
            note += "；访问码已启用或更换（其它设备需要重新输入）"
        elif patch.get("access") and patch["access"].get("code_hash", "") is None:
            note += "；访问码已关闭"
        state.store.event("info", note)
        response = JSONResponse({"ok": True, "changed": True, "config": settings.view(new_cfg)})
        if (patch.get("access") or {}).get("code_hash"):
            issue_cookie(response, new_cfg)
        return response

    @router.post("/api/settings/reset")
    async def reset_settings() -> dict[str, Any]:
        settings.clear()
        try:
            new_cfg = load_config()
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        state.rebuild(new_cfg)
        state.store.event("info", "设置已还原为 conf/pool.yaml")
        return {"ok": True, "config": settings.view(new_cfg)}

    
    return router
