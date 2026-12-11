# 代码结构

前后端分开放：后端是 `src/server` 下的一个 Python 包，前端是 `src/web` 下的一组静态文件（没有构建步骤，后端直接读盘发出去）。

```
src/
  server/                 # 后端
    pandl/                # 唯一的 Python 包（import pandl），顶层只留一个启动文件
      server.py           # 只有启动：create_app() + uvicorn（其他都按层分目录）
      web/                # HTTP 层：页面、/api/*、访问码与同源校验、静态资源
        app.py            # 组装应用：中间件 + 把下面这些 router 挂上去
        common.py         # AppState、建任务/取链时的公共判断（挂载匹配、就绪、取名）
        pages.py          # 页面与静态资源
        auth_routes.py    # /api/auth/*
        settings_routes.py# /api/config、/api/settings/reset
        submit.py         # MCP 用的一次性建任务：认来源、读清单、挑文件、建任务（网页那条仍走 jobs_routes）
        jobs_routes.py    # /api/overview、/api/jobs*、/api/entries*、/api/tick
        mcp_server.py     # /mcp：七个工具、token 门、自检
        mcp_routes.py     # /api/mcp/test、/api/mcp/token
        drives_routes.py  # /api/drives、/api/shares*、/api/openlist*
        health_routes.py  # /api/health/*
      pool/               # 业务层：下载池
        pipeline.py       # 调度、取链策略、删源、转存、状态机、重试与退避
        quark_account.py  # 夸克账号 = 协议客户端 + 挂载路径→目录的规则
        quark_login.py    # 扫码会话（过期、一次性领取、Cookie 判定与补全）
        aliyun_login.py   # 阿里云盘扫码会话（同上，换 refresh_token）
        probe.py          # 直链 Range 体检：能不能被 aria2 吃
      infra/              # 系统层：与网盘业务无关的本机事务
        config.py         # 配置合并（yaml + 网页覆盖层 + 环境变量）
        settings.py       # 设置读写与校验
        db.py             # SQLite（任务、条目、事件）
        auth.py           # 访问码
      api/                # 官方接口层：只说对方接口长什么样，不做决定
        openlist_api.py     # OpenList（列目录/取直链/容量/删除）
        quark_api.py        # 夸克官方接口（直链/分享转存/删除）
        quark_login_api.py  # 夸克扫码的官方链路（建码/轮询票据/换 Cookie）
        aliyun_login_api.py # 阿里云盘扫码的官方链路（建码/轮询/bizExt 解码）
        aria2_api.py        # aria2 JSON-RPC
        shares.py           # 分享链接的域名与形态（只解析，不发请求）
        providers.py        # 各家官方支持到哪一步的表
  web/                    # 前端（纯静态）
    index.html            # 下载任务
    drives.html           # OpenList（挂载的盘）
    logs.html             # 记录
    settings.html         # 设置
    login.html            # 访问码登录页（设了口令才用得上，没有顶栏）
    app.css  common.js    # 全站样式与顶栏/轮询/格式化
    theme.js              # 配色三态（跟随系统/浅色/深色），在 head 里先跑，防白闪
    favicon.svg  icon-32.png  apple-touch-icon.png
tests/                    # pytest，留在仓库顶层
conf/                     # 非密基线：pool.yaml（手写、带注释、不入库）
data/                     # 用户数据：pool.db 任务库、settings.json 网页覆盖层（含 Cookie/令牌）、logs/（都不入库）
docs/                     # 设计、todo、流程图
```

分层判据只有一句：**只跟"对方接口长什么样"有关 → `api/`；能回答"本项目要不要这么做" → `pool/`；与网盘无关的本机事务 → `infra/`；HTTP 与页面 → `web/`。** 依赖方向自上而下（`web → pool → infra`，三者都可以用 `api`），不许反过来。每个目录该放什么、踩过的坑见 [`gotchas.md`](gotchas.md) 的「分层」一节。

> 2026-11-24 起按层分目录。`docs/plan.md` 以及更早的讨论记录（`.agent/notes/`）里出现的 `src/server/pandl/pipeline.py`、`server.py`、`db.py`、`aria2.py`、`shares.py` 等路径，指的就是上面这些新位置。

`conf/`、`data/`、`src/web` 都按仓库布局就地读取（不是从安装好的包里找），所以这个项目是「仓库即部署」：`pip install -e .` 只是让 `pandl` 可 import。
