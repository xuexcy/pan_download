# MCP 入口

给 agent 用的接口：把一条网盘分享链接（或者一块挂载里的路径）递过来，就建一条下载任务。

它不是一个独立服务，而是挂在同一个进程的 `/mcp` 上——任务库、worker、各家账号都在这份
`AppState` 里。另起进程就得再开一次 SQLite、再抢一遍 aria2 的队列、还得同步两份配置。

```
POST http://127.0.0.1:8770/mcp/          header: Authorization: Bearer <token>
transport: streamable-http（无状态）
```

代码：`src/server/pandl/web/mcp_server.py`（工具 + token 门）、`web/submit.py`（真正建任务的逻辑）、
`web/mcp_routes.py`（设置页的「测试」与「生成 token」）。

## 1. 七个决定

1. **内嵌，不另起进程**：见上。
2. **token 与访问码是两套凭据**：访问码管「人开网页」，token 管「agent 调工具」。没配 token 时
   `/mcp` 根本不挂载（回 404，不是 401）——客户端据此就能分清「这台机器没开这个功能」。
3. **七个工具**：`submit_download`、`share_files`、`job_status`、`list_downloads`、`job_failures`、
   `job_log`、`control_job`。名字对齐旧 `quark-download` MCP 的习惯，但一个工具管一类事，
   而不是每家一个。
4. **同一条分享重复提交 = 补文件，不是第二条任务**：`UNIQUE` 之外再看「有没有没跑完的同一 share_id」，
   有就只把新挑的文件追加进去，回 `reused: true`。agent 重试、断点补集都不会把任务搞成两份。
5. **立刻返回摘要，不阻塞**：建好任务就回 `{ok, job_id, files, bytes, dest, ...}`，下载由 worker
   在后台跑；不要指望一次调用等到下完（那条路要么超时、要么把连接挂住）。
6. **不暴露配置写**：能改 OpenList、能删云端副本的接口不该让 agent 碰；要改让用户在设置页改。
7. **工具一律 `async def`**：worker 与各家客户端都是 async，fastmcp 会把同步函数丢进线程池，
   在那边 `await` 一下就是 `RuntimeError: no running event loop`。

## 2. 挂载与认证

- `http_app(path="/", transport="streamable-http", stateless_http=True)`：它自己会被 mount 到
  `/mcp`，path 再写 `/mcp` 就变成 `/mcp/mcp`。
- **`stateless_http=True`**：这些工具没有会话状态，服务重启不该让客户端手里的 `mcp-session-id`
  全部作废，也省掉「先 initialize、后面每个请求都带 session 头」这一串。
- session manager 的 lifespan 必须在主 app 的 lifespan 里嵌套进入，否则第一个请求就报
  「Task group is not initialized」。
- token 由 `TokenGate`（一个 ASGI 中间件）按请求读 `state.cfg.mcp_token`：改完设置立刻生效，
  不用重启，也不用把 fastmcp 的 auth provider 焊死在一个静态 token 上。比较用
  `secrets.compare_digest`。
- 网页的 `access_gate` 要放行 `/mcp` 前缀：agent 不带 cookie，不能被 302 送到登录页。
- **`/mcp` 与 `/mcp/` 都能用**：Starlette 的 `Mount` 只认带斜杠的，另一个会被 307 到 `/mcp/`，
  而多数 MCP 客户端不跟 POST 重定向（看到 307 就当连不上）。所以最外层挂了一个 `TrimSlash`
  中间件，把 `/mcp` 补成 `/mcp/` 再往下交，页面里给出的地址就不用逼人记那根斜杠。
- 默认只听 `127.0.0.1`；要跨机器用得让 `PAN_DL_HOST=0.0.0.0`，并且 token 至少 16 个字符。

## 3. 工具面

### `submit_download`

一条分享（或一块挂载里的路径）→ 一条任务。

| 参数 | 说明 |
| --- | --- |
| `share_url` / `path` | 二选一。前者是分享链接（可带提取码：`?pwd=` 或 `share_pwd`），后者是挂载里的绝对路径 |
| `share_pwd` | 提取码，链接里带了就不用再给 |
| `paths` | 只下这些（分享内的相对路径，跟 `share_files` 回的一模一样）；不给就全下；没命中的进 `unmatched`，不整单失败 |
| `name` | 任务名；不给就用分享标题（路径则用 `<盘> <目录名>`） |
| `transfer` | 要不要先转存到自己盘。不给就按这家网盘的默认（夸克/阿里/天翼/移动的分享都要转存） |
| `aria2` | 用哪套 aria2；不给用默认套件 |
| `delete_after` | **只对 `path` 有效**：`true` = 下完把网盘上那份原件删掉（跟网页上那个勾一样）。分享不适用——转存副本本来就是下完即删 |

不转存就只能走「直接从分享取链」，而这条路只有天翼、移动支持；对夸克、阿里传
`transfer=false` 会回 `transfer_required`。

### `share_files`

先看清单，再决定下什么。返回 `{title, provider, root_fid, total_files, total_bytes, files:[{path,name,size}], truncated}`。
`path` 是给 `submit_download(paths=...)` 用的**相对路径**，别自己拼。`limit` 默认 300。

### `job_status` / `list_downloads` / `job_failures` / `job_log`

- `job_status(job_id)`：一条任务的明细（进度按字节算、`percent`、`failed`）；带 `job_id` 时还逐文件列出
  `status` / `bytes` / `done` / `attempts` / `aria2`（这个文件交给了哪套）/ `via`（直链、代理、哪家 API）/
  `cloud`（转存副本删没删）/ `error`。不传 `job_id` 就是全部任务的摘要。
- 任务行里还有 `aria2`（这条任务实际用的那套，含回落到默认那层）/ `aria2_choice`（建任务时点名的），
  以及**只在卡住时出现**的 `waiting`（「容量不够，等待中（这块盘可用 3 GB，这一条要 5 GB）」这类）。
  `status` 说 `running` 却半天没动静时看它，别把它当失败。
- `list_downloads()`：最近任务一览（比上面少 `counts`）。
- `job_failures(job_id?)`：哪些文件没下成、试了几次、报的什么错、用的哪套 aria2（最多 100 条）。
- `job_log(job_id, tail=120)`：这条任务自己的日志（转存、取链、提交 aria2 的每一步）。
  `job_failures` 只给一句报错，要看清「走的哪条路、对方怎么回的」就看这里；任务删了日志也还在。

### `control_job`

`action` ∈ `pause` / `resume` / `retry_failed` / `cleanup_cloud` / `delete`，默认 `status`。

- `resume` 对「还没挑文件」的任务等于「全都要」（跟网页那个按钮一个意思）。
- `cleanup_cloud` 是「补删云端」：把这个任务里该删但没删掉的转存副本再删一遍，
  回 `{deleted, failed, dirs}`。删除任务前如果 `cloud_not_clean`，可以先试这个。
- `delete` 走 `worker.purge_job()`：先让 aria2 停手，再清云端副本，都成了才删记录；
  云端没清干净就回 `cloud_not_clean`，让用户去网页上勾「强制删除」，而不是替用户决定「删了吧」。

## 4. 返回契约

成功一律 `{ok: true, ...}`；失败一律 `{ok: false, error_code, message, hint}`，**不抛协议错**——
抛 traceback 对 agent 没有信息量，说清「为什么」它才能自己改参数重试。

| error_code | 什么时候 | 怎么办 |
| --- | --- | --- |
| `source_required` | 两个来源都没给 | 给 `share_url` 或 `path` |
| `share_unrecognized` | 链接不是这七家之一 | 换一家，或改用 `path` |
| `provider_not_supported` | 认出来了但还没有分享适配器 | 见 [`todo.md`](todo.md) |
| `no_account` | 池子里没有能下这条分享的账号 | 去网盘页加一个并登录 |
| `share_not_ready` / `share_unreadable` | 账号/凭据/接口暂时不行 | 看 `hint` 与网盘页的体检灯 |
| `empty_share` | 分享里没文件 | 确认是不是空目录 |
| `path_not_found` | `paths` 一个都没命中 | 先 `share_files` |
| `path_not_mounted` / `not_ready` | 路径不在任何挂载下 / 这块盘现在下不了 | `hint` 里列了现有挂载 |
| `nothing_to_download` | 目录里没有文件 | — |
| `openlist_unreachable` | OpenList 连不上 | 看顶栏那盏灯 |
| `unknown_aria2` | 套件名不存在 | 用设置页里的套件名 |
| `too_many_jobs` | 未完成任务太多（默认 50） | 先清掉一些任务 |
| `bad_name` | 任务名重复或带非法字符 | 换一个名字 |
| `job_not_found` | `job_id` 不存在 | `list_downloads` |
| `cloud_not_clean` | 删任务时（或补删云端时）副本没清干净 | 先 `control_job(action="cleanup_cloud")`，还不行再去网页上强制删除 |

## 5. 和网页共用什么

`submit.py` 干的是网页 `/api/jobs` 干的同一件事：认来源 → 解析分享 → 读清单 → 挑文件 →
`create_job` → 写条目。两边共用的是 `common.py`（挂载匹配、就绪判断、取名）与 `db.py`（落库字段），
所以状态机、进度算法、云端清理只有一份实现，MCP 与网页看到的任务是同一批。

不共用的是「建任务」这一段编排本身：网页要先建一条挂起的空任务、等服务端把清单读回来再勾选
（`await_pick`），MCP 一次调用就要结果（`await_pick=False`、`configured_at` 立刻有值，调度器那两道闸门自然通过）。
两条路径暂时并存，合并的代价与时机记在 [`todo.md`](todo.md)。

## 6. 配置

```yaml
mcp:
  # agent 调工具用的凭据。留空 = /mcp 不挂载。
  token: ""
  # 未完成的任务最多几条，超了拒绝新提交（防止 agent 循环建任务把队列灌满）
  max_jobs: 50
```

- 环境变量 `PAN_DL_MCP_TOKEN` 优先于配置文件。
- 网页保存的 `conf/settings.json` 也能改这两项，改完立刻生效（token 门按请求读配置）。
- `fastmcp` 在可选依赖里：`uv pip install -e '.[mcp]'`。没装时 `/mcp` 不挂载、设置页那盏灯给红灯
  并说明怎么装，网页其余功能一点不受影响。

## 7. 设置页的卡片

设置页 → MCP：

- token 输入框（只回掩码，留空/回掩码都表示不改）+「生成」+「复制地址」+「关闭 MCP」。
- 挂载地址直接显示 `http://<当前地址>/mcp`。
- 红黄绿灯 + **检测时刻（精确到秒）**：
  - 绿 = 进程里真的走了一遍 initialize + tools/list，`7 个工具可用`；
  - 黄 = 门是通的但 token 不对（或者输入框里的新 token 还没保存）；
  - 红 = 没装 fastmcp / 没配 token / mount 不通。

自检走的是**挂载后的那个 app**（经过 token 门），所以「装没装」「token 对不对」「路径通不通」
「工具注册上了没」一次全验完，不用拿 curl 去试。

## 8. 客户端怎么接

```json
{
  "mcpServers": {
    "pan-download": {
      "type": "http",
      "url": "http://127.0.0.1:8770/mcp",
      "headers": { "Authorization": "Bearer <设置页里那个 token>" }
    }
  }
}
```

stdio 客户端可以再套一层 `fastmcp` 的 HTTP 代理，或直接用支持 streamable-http 的客户端。

## 9. 测试

- `tests/test_mcp_protocol.py`：没 token 时不挂载（404）、错 token 401、真 token initialize +
  七个工具、错误以数据返回、访问码不拦 `/mcp`、自检绿/黄/红与时刻格式、掩码回传不算改、改完立刻生效。
- `tests/test_mcp_tools.py`：用假夸克分享走 `tools/call`——建任务（`configured_at` 有值、
  不 `await_pick`）、同分享复用、挑子集、路径不存在、三个查询工具、`control_job` 的
  暂停/继续/重试失败/补删云端/未知动作；`job_log` 真的读到那条任务的日志；`job_status` 的逐文件明细带
  `aria2`/`via`；`submit_path` 用假 OpenList 直接调函数（含 `delete_after`）。
