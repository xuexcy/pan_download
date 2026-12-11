# 设计与结构

一句话：把网盘里的东西交给 aria2 下到本机，云端该留的留、该删的删。网盘的读写都走 OpenList（夸克另有原生通道），aria2 可以有多套。

## 1. 进程形态

- 单 Python 进程：`python -m pandl.server`，FastAPI 起在 `127.0.0.1:8770`。
- 状态只有一个 SQLite 文件（默认 `state/pool.db`，WAL）。
- 前端是 `src/web` 下的静态文件，没有构建步骤，后端直接读盘发出。
- 外部依赖两个：OpenList（列目录、取直链、删、容量）与 aria2（JSON-RPC）。

## 2. 分层

文件树、每个文件干什么见 [`structure.md`](structure.md)。

判据：只跟"对方接口长什么样"有关 → `api/`；能回答"本项目要不要这么做" → `pool/`；与网盘无关的本机事务 → `infra/`；HTTP 与页面 → `web/`。依赖方向 `web → pool → infra`，三者都可用 `api`，不许反过来。

## 3. 取链的三条路

一个文件要交给 aria2，先得拿到一个能下到字节的地址。按网盘配置走不同分支：

| 路 | 触发条件 | 地址 | 附带的头 |
| --- | --- | --- | --- |
| 直链 | 默认 | OpenList `fs/get` 给的 `raw_url` | 它给的 header（各家不同） |
| 代理 | 存储开了 Web 代理，`fs/get` 的 `raw_url` 就是 `/p/…?sign=` | 直接用 `raw_url` | 无（由 OpenList 中转） |
| 夸克直链 | 这个盘勾了「直连」且填了 Cookie | 夸克 `file/download` 给的一次性地址 | Cookie、Referer、UA |

代理这条路只是把地址换成 OpenList 的签名地址（让 aria2 不必带驱动自己的头）；OpenList 本机实测是 302 跳存储 CDN，没有真转发流量——要真转发得给存储开 Web 代理。拿不到 `sign` 时回落到直链并记一条 warn。

## 4. 建任务的两种入口

- **挂载路径**：选 OpenList 挂载里的文件或目录。目录会递归列全（单任务上限 5000 个文件，超了记 warn 并标 `truncated`）。任务名可留空，留空用「盘 名字」并自动去重。
  网盘页勾多项时一次 `POST /api/jobs {"paths": [...]}`：后端按盘分组，**一块盘一个任务**——勾 3 项在同一块盘就只产生 1 个任务（一个任务只能属于一块盘，所以跨盘勾选才拆成多个，仍是一盘一个）。合并任务取所选路径的公共父目录当 `subpath`，条目 `rel_path` 一律相对这个父目录，云端层级因此原样落盘：`{dest_dir}/{任务名}/{rel_path}`（任务名唯一，不再套「网盘-父目录」那层）。同一路径被重复选中（勾了目录又勾里面的文件）按 `rel_path` 去重；合计仍受 5000 上限。只勾一项时仍走原来的单项目分支（单文件的 `rel_path` 就是整条路径，行为不变）。
- **分享链接**：先识别网盘（`api/shares.py` 认 7 家），目前只有夸克能直接建任务；别家明确提示"识别到但不支持，可以先转存再按挂载路径下"。
- **复制已有任务**：详情头的「复制任务」只做预填——`GET /api/jobs/{id}/copy` 给回名字（`-副本`，重名后退）、来源（分享链接原文 / 挂载点+子路径）和提取码，页面把它们填进新建表单；点「保存」仍走上面两条路，下载方式和勾文件照旧。提取码不放进 `/api/overview`，只在这个接口里取。

分享任务与路径任务的差别：分享任务的云端目录**由程序管理**（转存进来 → 下完删掉），路径任务碰的是用户自己的文件。

## 5. 调度

一次 tick = `poll()` + `schedule()`，后台每 `poll_interval`（默认 5 秒）跑一次，也可以手动 `POST /api/tick`。

- `poll()`：问一遍在途条目（`queued`/`downloading`）的 aria2 状态。`complete` 时核对字节数才置 `verified`；`error` 计入失败并按退避重排；`waiting` 写回 `queued`；aria2 里被移除的置 `removed`（不重投，界面上写着「aria2 里没了」可重试）；`paused` 写回条目。
- `schedule()`：按「网盘账号 + 方式（转存/不转存）」分组，**每条队列每轮推一批**——清云端 → 闸 → 按容量取件 → 转存（一批一次 `save` + 回查）→ 逐条提交，见 [`account-queues.md`](account-queues.md)。条目的先后只由 `queue_seq`（入队时按 `dir/name` 定）决定，同一账号上多个任务严格 FIFO。**不管下载并发**——同时跑几个是 aria2 的 `max-concurrent-downloads`；下载侧唯一的闸是 aria2 排队阈值（`queue_pause_threshold` / `queue_resume_threshold`，按实例算名额、取件时按条目目标扣）。按体积卡的只有**转存**那一步（该盘可用容量，按需真读单盘，不记账）：`max_batch_gb` 那种「按下载量卡」的做法没有回来，见 [`todo.md`](todo.md)「还没遇到相关问题」。
- 失败退避：第 n 次失败等 `retry_backoff × n` 秒，封顶 30 分钟；次数超过 `max_attempts` 就 `failed`。同一轮里刚失败的条目不在本轮重投。

提交换套件时按 **条目 → 任务 → 默认** 三级回落：条目上记过哪套就一直用它（续传必须回同一台机器），任务上建的时候可以指定，都没有就用默认套件。

## 6. 状态

条目：`pending` 等待 → `linking` 取链 → `queued` 已交 aria2 排队 → `downloading` 下载中 → `verified` 字节对得上 → `cleaned` 收尾完成；中断态有 `retry`（等重试）、`failed`、`cancelled`（只剩老数据：早期「取消任务」留下的收尾态）、`paused`（单文件暂停）、`removed`（aria2 里没了，可见可重试）和 `deleted`（用户点了 ✕，界面不再显示，也不能再重试）。

任务状态由条目汇总：全都 `cleaned`/`removed`/`deleted` → `completed`；还有在途或在等 → `running`；有失败 → `failed`；其余 `pending`。暂停是任务级开关，复用一个状态位，页面上只显示一个状态。

## 7. 云端清理

两件事，规则不同：

- **挂载盘原件**：默认不删、页面上也不提这件事。用户在网盘页勾了「下完删网盘原件」才删（走 OpenList 接口），删前弹确认，任务页写一句「下载完会删源文件」。
- **分享任务**：转存副本下完必删，没有开关，任务页也不写这句话。
- **分享转存副本**：程序自己造的，必删，一个文件下完立刻删一个（为的是边下边腾配额）。

删完文件要顺手清空目录：自底向上，每级现列一次确认真空才删，上界是「挂载点 + 任务起点」，挂载点本身永不动。判断"空了"不能只看 OpenList：本任务还有条目要落进这个目录（或它的下级）时目录得留着——分享是"要用才转存"，第 2 集还没转存时 Season 01 看着就是空的。

任务完成时再跑一次兜底：重试删失败的文件 + 递归清残留空目录。失败只写 `cloud_state=failed` 并记 warn，不会把任务标失败；页面上有「补删云端」可以再补一次。

## 8. 夸克分享链路

落点 `<挂载目录>/<转存目录>/<任务名>/<分享里的原目录>/`（转存目录是 `DriveConf.share_root`，默认 `pan_download`，网盘齿轮里可改；挂载目录指 OpenList 挂载点对应的那个云盘目录，按存储的 `root_folder_id` 认），**按任务名分，不按分享 ID**——任务名必填且唯一，所以同一条分享可以建多个任务，各转各的副本、各删各的树。

按需转存：某个文件轮到了才转它（转一份占一份配额），转完记下新的 fid，取直链下载，下完删副本。任务收尾只删 `<任务名>/` 这一级。

名字是硬约束：空、超 120 字、含 `/ \ : * ? " < > |`、与已有任务重名，建任务时都会被拒——它同时是云端目录名；建好之后不再给改（详情头只显示，`PATCH` 回 405），要换名字只能删了重建。

## 8.5 各家网盘接到哪一步

`api/shares.py` 只负责认链接（哪家、分享 ID、提取码），**不负责能不能下**。能不能下写在 `api/providers.py` 的一张表里：谁能处理分享（读分享 → 转存 → 建任务）、这家的分享要不要先转存进自己的盘（网盘页「分享文件」那一列：需要转存 / 不需要转存 / 转存、不转存都行 / 待确认）、谁能直连（官方直链，不走 OpenList 流量）、还没接的那家缺什么凭据。两条路都通的盘多一个 `DriveConf.share_default`（`transfer` / `direct` / 空 = 按厂商说法）：它只决定新建分享任务时那个「是否转存」下拉的初值，不改变任务本身能选什么；把它设成 `direct` 只对天翼、移动开放，夸克/阿里在保存设置时就会被拒。

一句话只在这里写一次。以前它散在三处——建任务接口的报错、网盘页粘贴分享的提示、设置页的直连开关——每接一家要改三个地方，说法还各不相同。

接一家照夸克的样子分三层：

1. `api/<家>_api.py`：只管 HTTP 与签名，不认识"任务"（认 fid、认分享、取直链、删文件）；扫码登录同样是两半：官方链路在 `api/<家>_login_api.py`，会话与 Cookie 判定在 `pool/<家>_login.py`；
2. `pool/<家>_account.py`：把 OpenList 的挂载路径翻成那家的目录 fid，并缓存起点；对外给「按 rel_path 找 fid、取直链、删 fid」这几件事；
3. 打开 `api/providers.py` 里那家的 `shares` / `direct`，把 `needs`/`todo` 改成实话。

现况：夸克、阿里、天翼、移动四家接完（分享 + 直连）；115、百度、123 都只到"认链接"，粘贴分享时会直接说还差什么，而不是给一个看不懂的错误。

## 9. 数据模型

- `jobs`：`id`、`drive`（哪个盘）、`mount`、`subpath`、`name`、`status`、`paused`、`aria2`（任务级套件）、`delete_after`（`cloud` = 下完删源）、`share_id`/`share_pwd`/`provider`（分享任务）、`transfer_fid`（转存根目录）、`note`、时间戳。
- `entries`：`rel_path`、`name`、`size`、`status`、`gid`、`aria2`、`via`（`proxy`/`direct`/`quark`）、`url_host`、`total`、`done`、`attempts`、`next_try_at`、`error`，以及云端三件套 `cloud_state`/`cloud_path`/`cloud_fid` 与分享用的 `share_fid`/`share_token`。
- `events`：时间、级别、任务、条目、正文。记录页读它。

建表在 `infra/db.py`，加列走 `MIGRATIONS`（`PRAGMA table_info` + `ALTER TABLE`），老库打开自动补。

## 10. 接口

按模块分在 `web/*_routes.py`：

- 页面：`/`、`/drives`、`/settings`、`/logs`、`/login`，静态资源带 `?v=<mtime>` 与 `no-store`。
- 认证：`/api/auth/state|login|logout|verify`。
- 配置：`GET/PUT /api/config`、`POST /api/settings/reset`。
- 任务：`GET /api/overview`、`GET /api/events`、`GET /api/jobs/{id}/log`、`POST /api/jobs`、`PATCH /api/jobs/{id}`（任务名不可改，只回 405 说明原因）、`POST /api/jobs/{id}/{pause|resume|retry-failed|cleanup-cloud|purge}`、`POST /api/entries/{id}/{pause|resume|retry|delete}`、`POST /api/tick`。
  其中 `purge` 只删下载任务（先让 aria2 停手 → 清这次任务留在云端的东西 → 都成了才删记录，aria2 里那条任务按暂停留着当痕迹），不接受任何「顺手删文件」的参数；云端没清干净就中止并回 **409**，任务与条目原样留着。body 只认一个 `{"force": true}`：用户看到 409 后选「强制删除」再发一次，就照删账、把没清掉的项数如实回给前端。
  `GET /api/jobs/{id}/log` 直接读磁盘上的任务日志（`{logs_dir}/jobs/{id}.log`），**不查库**：任务删了日志还在。
- 网盘：`GET /api/drives`、`GET /api/shares/parse`、`GET /api/shares/inspect`、`GET /api/openlist/list`、`GET /api/openlist/mounts`、`POST /api/drives/{key}/probe`。
- 体检：`GET/POST /api/health/openlist`、`POST /api/health/quark`、`GET /api/health/aria2`、`GET /api/health/aria2s`。
- MCP：`POST /mcp/`（streamable-http，独立 Bearer token）、`POST /api/mcp/test`（设置页那盏灯：在进程里自己走一遍 initialize + tools/list）、`POST /api/mcp/token`（生成 token，保存后才生效）。

### 10.5 MCP 入口

内嵌在同一个进程的 `/mcp` 上，七个工具（`submit_download`、`share_files`、`job_status`、`list_downloads`、`job_failures`、`job_log`、`control_job`），
token 与访问码是两套凭据，没配 token 时不挂载。建任务走 `web/submit.py`：它复用 `common.py` 的挂载匹配、就绪判断、取名与 `db.py` 的落库字段，
所以状态机、进度算法、云端清理仍然只有一份；但「先建空任务、等勾选/草稿」那条网页专用流程仍留在 `jobs_routes.py`，两条路径暂时并存（见 [todo.md](todo.md)）。
设计取舍、返回契约、错误码、客户端接法与自检细节见 [mcp.md](mcp.md)。

## 11. 页面职责

- **任务页**：左栏任务卡（状态灯、进度三段），右侧详情（任务名只读、来源 → aria2 连通灯、逐文件块与操作）。
- **网盘页**：浏览 OpenList 全部挂载（面包屑、搜索当前目录、多选批量下载），齿轮弹窗改这个盘的设置（直连、Cookie），另有添加网盘与逐盘体检。
- **设置页**：OpenList、aria2 多套配置、任务池参数、访问控制、文件位置。
- **记录页**：事件流，按级别与任务筛。
- **顶栏**：logo + 四个导航 + OpenList 连通灯与上次测试时间 + 配色开关。aria2 的连通性不在这里，跟着任务走。

## 12. 配置

三层叠加：`conf/pool.yaml`（非密基线）→ `data/settings.json`（网页改的，0600，整体覆盖，含凭据）→ 环境变量（`PAN_DL_*`，含各盘 Cookie 与 `PAN_DL_MCP_TOKEN`）。网页保存走"校验 → 落盘 → 热换 `AppState`"，不重启进程。

MCP 只有两项：`mcp.token`（留空 = 不挂载）与 `mcp.max_jobs`（未完成任务上限，默认 50）。

## 13. 部署

进程一个，端口 8770。访问码可选（开了就整站挡住，接口回 401、页面跳登录）。所有写接口要求同源（带 `Origin` 的不同源一律 403），Cookie 类凭据出前端只给掩码。

监听地址不写死：默认 `127.0.0.1:8770`，`PAN_DL_HOST` / `PAN_DL_PORT` 才放开（写错直接报错退出）。正式环境是飞牛 NAS 的 `/vol2/1000/xuechengyun_project/pan_download`，跑成 systemd 单元 `pan_download`、`PAN_DL_HOST=0.0.0.0` 对局域网开 8770，OpenList（5255）与 aria2（6800）都用本机回环——具体步骤见 [`deploy.md`](deploy.md)。
