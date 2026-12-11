# pan_download

一个跑在 NAS 上的**多网盘下载池**：粘一条分享链接或点一个挂载目录，它负责把文件转存、取直链、交给 aria2 下到本地，下完再清掉云端副本。

解决的是「单个网盘容量太小、装不下一次要下的分享」：把一个分享切成多批，转存一批、下完、删副本、再转下一批。同时管住账号层面的额度——每块盘一条队列，转存前的容量按需真读，撞上「装不下 / 名额满」就退避重试，而不是整批失败。

界面是一个网页（下载任务 / 网盘 / 记录 / 设置），另有一个可选的 MCP 入口给 agent 建任务、看进度。

## 现在能做什么

- **分享转存**：夸克、阿里云盘、天翼云盘、移动云盘四家都通了「转存副本 → 取直链 → 下完删副本」。115、123、百度只识别链接、会说明还没接。
- **下载链接三条路**：OpenList 的 `fs/get` 直链、`{OpenList}/d/...` 代理一跳、本项目自己拿凭据向网盘要直链（夸克 / 天翼 / 移动；阿里这一档不开放，见 [`docs/features.md`](docs/features.md)）。
- **登录**：四家都能在网盘页扫码登录，凭据只写进本项目自己的配置，不碰 OpenList 的存储（见 [`docs/netdisk-login.md`](docs/netdisk-login.md)）。
- **目录树勾选**：分享目录树顶有一行「全部文件」，勾一下全选、再点一下全不选，取消几个显示半选。
- **aria2 套件**：可以配多套（不同机器 / 不同下载目录），建任务时选一套；进度、暂停/继续、重试失败、删除任务、补删云端都在任务页。
- **下完删源**：网盘页勾选后，文件校验通过就从网盘删掉，并自底向上清空目录（挂载点不动）。
- **访问码**：可选，开了整站先过登录；MCP 用独立的 Bearer token，两者互不通用。

## 依赖的外部组件

- **OpenList**（只读）：提供已挂载网盘的目录、直链、容量。本项目不新增存储、不改它的配置。
- **Aria2**：实际下载。URL 与 header 由本项目取好后交给它。

## 快速开始

```bash
uv venv -p 3.13 .venv
uv pip install -e ".[dev]"                   # 把 src/server 下的 pandl 装成可 import（editable）
cp conf/pool.example.yaml conf/pool.yaml     # 填 OpenList token、aria2 地址与下载目录
.venv/bin/python -m pytest -q                # 用例全走 MockTransport / 假传输，不碰真机
.venv/bin/python -m pandl.server             # 前台跑，打开 http://127.0.0.1:8770
bin/start.sh                                 # 或后台跑；PID 在 data/pan_download.pid，停用 bin/stop.sh、重启用 bin/restart.sh
```

默认只听 `127.0.0.1:8770`。要让局域网访问给 `PAN_DL_HOST=0.0.0.0`，端口用 `PAN_DL_PORT`，两种起法都认这两个变量。

## 四个页面

| 页面 | 路径 | 一句话 |
| --- | --- | --- |
| 下载任务 | `/` | 左侧任务卡 + 内联新建表单；右侧选中任务的进度、逐文件状态与操作。任务名就是落盘和云端的目录名，建好不能改。 |
| 网盘 | `/drives` | 上面是 OpenList 挂载（只读浏览、加进下载池、勾选下载），下面是网盘账号（下载链接提供方、Web 代理、凭据、扫码登录、分享文件）。 |
| 设置 | `/settings` | OpenList 地址与 token、多套 aria2、任务池参数、访问码、文件位置；保存即热生效。每个外部 API 旁边都有测试按钮和红黄绿灯。 |
| 记录 | `/logs` | 全局事件流（建任务、逐文件完成、失败重试、设置保存、调度异常），可按级别与任务过滤。 |

顶栏那盏灯是 OpenList 的连通状态（绿通 / 黄通但参数有误 / 红不通），点一下重测；aria2 不在这里，它跟着任务走，显示在任务详情的来源后面。配色跟随系统，也可以手动切浅色/深色。

## 配置与数据

- `conf/pool.yaml`：手写基准，带注释，页面不会改它。
- `data/settings.json`：页面上改的东西写这里（稀疏、0600，含各盘 Cookie/令牌，所以跟着用户数据放 `data/`、不进版本库），读取时深合并覆盖在 yaml 之上——所以注释和结构不会被页面改乱，「还原默认」就是删掉这个文件。
- `data/`：`pool.db`（任务、条目、事件）、`settings.json`（页面保存的覆盖层，含凭据）、`logs/`、`pan_download.pid`、天翼扫码会话 `tianyi_sessions.json`。
- 密钥只回掩码，页面把掩码原样提交回来等于「不改」。

## 部署

正式环境是飞牛 NAS 上的 systemd 服务，**仓库即部署**：rsync 到 `/vol2/1000/xuechengyun_project/pan_download`，`sudo systemctl restart pan_download`，开在局域网 8770。目录、单元文件、验收与更新步骤见 [`docs/deploy.md`](docs/deploy.md)。

没有明确指令不要部署、不要 push。

## MCP 入口

挂在同一进程的 `/mcp` 上，agent 把分享链接或挂载路径递过来就能建任务；没配 token 就不挂载。工具与返回契约见 [`docs/mcp.md`](docs/mcp.md)。

## 测试

```bash
.venv/bin/python -m pytest -q          # 全量
.venv/bin/python -m pytest tests/test_pick_tree_base.py -q   # 只跑某一块
```

用例只用 `MockTransport`、假的 aria2/OpenList、内存库，不碰真机也不写 `conf/`。需要真实网络的验收记在 [`docs/pan_progress/`](docs/pan_progress/README.md)。

## 文档

设计不写在这里，都在 `docs/`：

| 文档 | 内容 |
| --- | --- |
| [features.md](docs/features.md) | 功能进展（给人看的）：现在能做什么、怎么用、边界在哪 |
| [plan.md](docs/plan.md) | 设计与结构：分层、取链三条路、调度与状态、云端清理、数据模型、接口、安全 |
| [structure.md](docs/structure.md) | 代码结构：目录树、分层判据、为什么是「仓库即部署」 |
| [deploy.md](docs/deploy.md) | 部署：NAS 上的目录、venv、systemd 单元、验收与更新 |
| [channels.md](docs/channels.md) | 取链矩阵：来源 × 转存 × 谁给直链 × 是否过 OpenList 流，标明已实现 / 可做 / 不存在 |
| [pan_progress/](docs/pan_progress/README.md) | 一家一块盘的实测记录：接口、坑、每条链路验到哪一步 |
| [netdisk-login.md](docs/netdisk-login.md) | 扫码登录：四家的协议步骤、凭据落在哪、为什么只进本项目 |
| [account-queues.md](docs/account-queues.md) | 账号队列：为什么按账号排队、容量怎么读、退避与名额 |
| [transfer-quota.md](docs/transfer-quota.md) | 转存配额：32003 为什么卡死、装批、回查、写退避 |
| [mcp.md](docs/mcp.md) | MCP：`/mcp`、工具、token 门、返回契约与设置页那盏灯 |
| [todo.md](docs/todo.md) | 还没做的事、已知观察点、没验过的链路、明确的非目标 |
| [gotchas.md](docs/gotchas.md) | 踩过的坑与实现约定：aria2 错误解析、静态资源版本戳、防轮询覆盖、状态优先级、测试别碰真库等 |
| [diagrams/flow.png](docs/diagrams/flow.png) | 四家网盘下载方案流程图 |

## 约定

- 设计、代码结构、讨论、todo 都放 `docs/`，不要堆进 README。
- agent 的操作与结果放 `.agent/`，备份放 `.agent/agent_bak`。
- 没有明确指令不要 push；不写版本流水账，文档只保留当前版本说明。
