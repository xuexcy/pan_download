"""启动入口。

`python -m pandl.server` 从这里进来：组装应用（`pandl.web.app`）并起 uvicorn。
别的都不放在这一层——业务在 `pandl.pool`，系统设置在 `pandl.infra`，
各家的接口形态在 `pandl.api`，HTTP 路由与页面在 `pandl.web`。
"""

from __future__ import annotations

import os

from .web.app import create_app

__all__ = ["bind", "create_app", "main"]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8770


def bind() -> tuple[str, int]:
    """uvicorn 的监听地址。

    默认只开回环（`127.0.0.1:8770`）：本机自己看够了，也不白白把整站摊在局域网上。
    部署到 NAS 要让局域网访问，用 `PAN_DL_HOST=0.0.0.0` 放开（端口同理 `PAN_DL_PORT`）。
    写错就直接报错退出，不静默退回默认值——端口被占了还听不见，比报错难查得多。
    """

    from .infra.config import ConfigError

    host = os.environ.get("PAN_DL_HOST") or DEFAULT_HOST
    raw = os.environ.get("PAN_DL_PORT") or str(DEFAULT_PORT)
    try:
        port = int(raw)
    except ValueError:
        raise ConfigError(f"PAN_DL_PORT 不是整数：{raw!r}") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"PAN_DL_PORT 超出 1–65535：{raw!r}")
    return host, port


def main() -> None:
    import uvicorn

    from .infra import logsetup
    from .infra.config import load_config

    cfg = load_config()
    # 进程日志按天切、按设置里的天数留（默认 15 天）。挂在后台跑的时候没人看终端，
    # print 出去的东西只有落到文件里才算留下痕迹。
    logsetup.setup(cfg.logs_dir, cfg.logs_keep_days)
    host, port = bind()
    uvicorn.run(
        create_app(cfg),
        host=host,
        port=port,
        log_config=logsetup.uvicorn_config(cfg.logs_dir, cfg.logs_keep_days),
    )


if __name__ == "__main__":
    main()
