# 踩过的坑与实现约定

（从 `docs/todo.md` 里做完的条目沉淀下来的：这里记"为什么这样写"，避免以后重复踩。当前界面行为见 `README.md`，待办见 `docs/todo.md`。）

## 分层（目录怎么放）

包顶层只留 `pandl/server.py`（启动：`create_app()` + uvicorn），其余按层进四个目录：

| 目录 | 放什么 | 判据 |
| --- | --- | --- |
| `pandl/api/` | `openlist_api.py`、`quark_api.py`、`quark_login_api.py`、`aliyun_login_api.py`、`aria2_api.py`、`shares.py`、`providers.py` | 只跟"对方接口长什么样"有关：URL、参数、字段、错误码、分页边界、链接形态。不发业务判断、不重试、不写库、不看配置。 |
| `pandl/infra/` | `config.py`、`settings.py`、`db.py`、`auth.py`、`qr.py`、`text.py`、`joblog.py`、`logsetup.py` | 与网盘无关的本机事务：配置合并、设置读写、SQLite、访问码、二维码渲染这类通用工具。 |
| `pandl/pool/` | `pipeline.py`、`quark_account.py`、`quark_login.py`、`aliyun_login.py`、`probe.py` | 能回答"本项目要不要这么做"：取链策略、转存、删副本、空目录与 busy 保护、挂载路径→目录、扫码会话与 Cookie 怎么存/怎么判有效、直链能不能被 aria2 吃。 |
| `pandl/web/` | `app.py`（只做组装）、`common.py`、`pages.py`、`auth_routes.py`、`auth_qr_routes.py`、`netdisk_login_routes.py`、`settings_routes.py`、`jobs_routes.py`、`drives_routes.py`、`health_routes.py` | HTTP 与页面：路由、中间件、静态资源、配置热替换后的重建。每个路由模块导出 `build(state, cfg) -> APIRouter`，`app.py` 只 include。 |

- **一句话判据**（用户 2026-11-25 的原话）：`server → 盘的业务逻辑 → 盘的官方 api`。拿容量举例：拉 OpenList 的容量数据是 `api/openlist_api.py`，把几家的容量整理成统一格式、要不要显示"未知"是业务层。
- **aria2 的接口也在 `api/`**：它是外部服务，`tellStatus`/`addUri` 这些是官方接口；而"查询失败了隔多久再试、最多试几次"是业务，写在 `pool/` 的调度里（`retry_backoff`、`max_attempts`、每轮 tick 重试）。
- **扫码拆两半**：官方接口（建码、轮询票据、票据换 Cookie 的那串请求）在 `api/quark_login_api.py`、`api/aliyun_login_api.py`；会话状态机、二维码渲染、Cookie 补全与有效性判定在 `pool/quark_login.py`、`pool/aliyun_login.py`。
- **依赖方向**：`web → pool → infra`，三者都可以用 `api`；不许反向（`infra` 不 import `pool`）。
- **别为了省事越层**：路由里不要直接拼夸克 URL，业务里不要读 `request`；跨层只传数据和异常，异常在 `web/app.py` 的 `exception_handler` 里统一翻成 HTTP。
- **路由模块别带 `from __future__ import annotations`**：FastAPI 会把 `body: dict[str, Any]` 当成字符串注解去解析，解析不出来就退化成 query 参数（表现为登录接口 422 `loc:["query","body"]`）。缺 `Any` 就显式 `from typing import Any`。
- **历史文档里的路径**：2026-11-25 之前写的 `src/server/pandl/pipeline.py`、`server.py`、`db.py`、`aria2.py`、`shares.py`、`probe.py`、`quark_account.py`、`config.py`、`settings.py`、`auth.py` 分别对应上表的新位置。

## 阿里云盘没有「本项目」这一档

2026-12-01 起关掉（`api/providers.py` 的 `AliyunAdapter.direct_off`）。原因：阿里**网页通道**对 `category=video` 的文件一律回 `url: ""` + `cdn_url: ""`（2026-11-29 复核 5 个 mkv 全如此，`method=GET`、`punish_flag=0`），视频只能让 OpenList 用开放平台通道换链；普通文件虽然能直连（20 B txt → `cn-hangzhou-data.aliyundrive.net`、`Range` 206），但同一块盘混两套口径，用户分不清哪个文件会失败。

落到代码上：`supports_direct("aliyun")` 恒为 false（`direct_off` 非空即关），`settings.normalize()` 里硬开直接抛 `ConfigError`（文案「阿里云盘不能选「本项目」：…」），`pipeline._link()` 的四条直连分支都加了 `providers.supports_direct()` 这道闸，网盘页的「本项目」选项由 `direct_supported` 决定、不再写死名单。

## 阿里云盘直连：refresh_token 只能是自己扫码的

阿里云盘官方接口认 `refresh_token`（转 `access_token` 后两小时有效），但**不能借用 OpenList 里那份**：OpenList 的「阿里云盘 Open」存储走的是第三方中转（`api_url_address = https://api.oplist.org/alicloud/renewapi`），它的 `refresh_token` 绑在那个中转的通道上，拿到我们自己的 `https://auth.aliyundrive.com/v2/account/token` 换 token 会直接回 `InvalidParameter.RefreshToken`（实测）。所以阿里云盘直连的前提是在网盘页齿轮里扫码登录一次，把 `refresh_token` 存进本项目自己的配置（`drive.refresh_token`）。

换直链之后拿到的 url 还是要有 `Referer: https://www.aliyundrive.com/` 与浏览器 UA 才让下（`api/aliyun_api.py` 的 `download_headers()`）；少了这两个，CDN 会回 403。

**视频文件经常不给直链。** `POST /v2/file/get_download_url` 对同一个账号：`/薛成韵-阿里云盘` 里传一个 20 B 的 txt、一个 1 MiB 的 bin，都能拿到 `https://cn-hangzhou-data.aliyundrive.net/...`；但那几个 2.5–6.4 GB 的 `.mkv` 回的是 200 + `"url": ""` + `"cdn_url": ""`（文件本身 `status=available`、`category=video`）。这不是协议层的问题，是网盘对视频不下发下载直链（转码/会员/风控一类）。所以：

- `download_url()` 遇到空 url 抛 `AliyunNoLink`（明确说"没给这个文件直链"，而不是继续去试备用 base 最后回一句难懂的 404）；
- 流水线里这一条改走 OpenList 流量（`via=direct`/\`proxy`），并记一条 warn「阿里云盘没给这个文件直链…改走 OpenList 流量」——单个文件回退，不影响整个盘；
- **分享转存出来的副本同样会被拒**（2026-11-29 真机：7.84 GB 的 4K mp4，转存后 `url`/`cdn_url` 还是全空），所以 `_link_share()` 收到 `AliyunNoLink` 也走同一个降级：`_link_transferred()` 拿 OpenList 的 `dl1-v6.aliyundrive.cloud` 直链接着下，不把任务记成「取链失败」（重启服务后点「继续」时副本已经在、转存那步被跳过，所以它还会现问一次挂载点）；
- 网盘页的「测直连」会连试 5 个最小文件，全被拒时说「试了 N 个文件都不给，这个盘更适合走 OpenList 流量」；
- 实测过的收尾动作：测完要把临时上传的文件删掉（OpenList `POST /api/fs/remove`），别留在用户盘里。
- **为什么 OpenList 能下视频、我们自研的不能**：OpenList 的阿里云盘存储是 `AliyundriveOpen` 驱动，勾了 `use_online_api`，走 `api_url_address = https://api.oplist.org/alicloud/renewapi` 这个中转，拿回来的是**开放平台 access_token**，请求打的是 `openapi.alipan.com/adrive/v1.0/openFile/getDownloadUrl`——开放平台对 `category=video` 的文件照样下发 `dl1-v6.aliyundrive.cloud/...`（实测 `Range: bytes=0-1023` 回 206）。我们自研的直连走的是**网页/客户端**接口 `api.aliyundrive.com/v2/file/get_download_url` + passport 扫码得到的网页 token，这条通道对视频只回空 `url`/`cdn_url`。
  - 实测对照：把 OpenList 存储 `addition.AccessToken`（364 字符）当 Bearer 打 `openapi.alipan.com/adrive/v1.0/user/getDriveInfo` → 200；打 `openFile/getDownloadUrl`（同一个 mkv）→ 200 且 url 是 `dl1-v6.aliyundrive.cloud`；用我们的网页 token 打同一个 openapi 端点 → `401 TokenVerifyFailed`。
  - 所以"视频不能直链"只对网页通道成立。实测复核（2026-11-29）：`/薛成韵-阿里云盘/alist共享` 里 5 个 mkv 的 `get_download_url` 全是 `url=""` + `cdn_url=""`（`method=GET`、`punish_flag=0`、`expiration` 照样有），同目录一个 20 B txt 能拿到 `cn-hangzhou-data.aliyundrive.net` 且 `Range` 206；体检按钮因此先挑非视频文件当样本，只有视频时提示「视频请走 OpenList」，不再笼统说「这个盘更适合走 OpenList 流量」。而且**大多数情况 aria2 拿到的本来就是 OpenList 换出来的 CDN 直链**（`via=direct`，流量不过 OpenList），只有那条存储开了 Web 代理，`raw_url` 才是 `/p/` 转发。
  - 想彻底不依赖 OpenList 换链，得有开放平台 token 的刷新通道；`api.oplist.org/alicloud/renewapi` 直接 POST 没打通（404 / TLS 断连），OpenList 存储里那份 `AccessToken` 也会过期且没有刷新手段，暂不作为默认方案。
- 2026-11-25 真机跑通：往 `/薛成韵-阿里云盘` 传 8 MiB 的 `.bin`，把 aliyun 的 `direct` 打开后建任务，条目 `via=aliyun`、`url_host=cn-beijing-data.aliyundrive.net`、`done=8388608/8388608`、`cloud_state=deleted`；随后把 `direct` 还原为关、任务 purge、本地目录删掉。

## 夸克 Cookie 从哪来

- **先看设置，再借 OpenList**：网盘页齿轮里填了就用填的；没填就去 OpenList 的存储列表里找 `driver` 以 Quark 开头、`mount_path` 与本盘挂载相同的存储，用它的 `addition.cookie`。只在该挂载能唯一对上一家时才借，多个夸克存储又对不上挂载就明确说"没 Cookie"，不瞎猜账号。
- **OpenList 存储的 `addition` 是明文 JSON**，`GET /api/admin/storage/list` 就能读到（必须 GET，POST 会落到前端返回 HTML）。这一层只读，绝不回写 OpenList 的配置。
- **起始目录也要借**：`addition.root_folder_id` 是 OpenList 里这个挂载的起点，夸克原生 API 不认挂载路径，所以借 Cookie 时一起借它，作为 `resolve()` 的第一档候选；只借 Cookie 会「账号能读、文件却找不到」。
- **上传后马上建任务会 `object not found`**：OpenList 有目录缓存，`PUT /api/fs/put` 之后立刻 `fs/get` 可能还是旧视图；`stat` 带上 `refresh: true` 就能看到。
- **挂载指向哪一级，OpenList 只认那一级**：Quark 存储的 `root_folder_id` 决定 `/薛成韵-夸克网盘` 能看见什么；账号根目录里的其他目录在挂载里看不到，所以"根目录有 5 个目录"不等于"挂载里有文件"。

## 直连自检

- **验直连别真下文件**：拿盘里最小的那个文件，`/1/clouddrive/file/download` 换一条直链，再对它发 `Range: bytes=0-0` 的 GET，看是不是 206 + `Content-Range`。读 1 字节就能判断"ack 得动、能多连接"，比跑一次完整下载快也便宜。实现见 `web/drives_routes.py` 的 `direct_sample()`（传输层可注入，测试用 MockTransport 假装 CDN）。
- **三类结果要分开说**：读不了账号（Cookie/登录态）、取不到直链（找不到 fid、超 50GB）、取到了但读不出内容（403/302）。三种的处理动作完全不同，别糊成一句"直连不可用"。

## 分享任务的来源就显示用户粘的那条链接

- 建任务时把用户粘的**原文**存进 `jobs.share_url`，页面上原样显示（可点开）。别自己拼：`https://pan.quark.cn/s/xxx` 和 `https://pan.quark.cn/s/xxx#/list/share/<父目录 fid>` 打开后的落点不同，前者还要点一层才进目录——这是前端该照抄的部分，不是实现细节。
- 只有 `share_id` 没有链接时，就老实显示 `分享 <share_id>`，不要造一个看起来像原链接的地址。

## 删除任务：先按暂停（留痕）→ 清这次转存的 → 才删账

- 顺序是**先 pause 再清云端**，不能反过来：clear 云端失败时任务要能原样退回（文件还停着、点「继续」就接着下）。先清云端再停手的话，清不掉那一次文件已经被停了、任务又删不掉，用户只会看到一个动弹不得的任务。用户给的下单顺序也是这个：建任务日志 → 转存 → 提交 aria2 → 等它下完 → 清转存的副本。
- 三步，缺一不可（`Worker.purge_job(job_id, *, force=False)`，`src/server/pandl/pool/pipeline.py`）：`_deleting` 标记 → `update_job(paused=1)` → `_pause_aria2`（**可逆的 `aria2.forcePause`**，任务和记录都留着）→ `_purge_cloud` → 都成了才 `store.delete_job`。**没有 `_stop_aria2` 这一步**：不 `remove`、不 `remove_result`。路由 `POST /api/jobs/{job_id}/purge` 只做 404 检查再交出去，body 只认一个 `{"force": true}`，**不接受 `files` 参数**；`CloudNotClean` 一律翻成 **409**。界面永不删盘上的文件——那是用户的数据，要删请在 aria2 或网盘里自己动手。
- **云端没清干净 = 中止，不是继续**：`_purge_cloud` 数出 `failed` 时，没有 `force` 就抛 `CloudNotClean(failed, done)`，任务不删、条目停在 `paused`（用户点「继续」还能接着下）、脏条目标 `cloud_state=failed`。页面上两处同步：详情头一行警告、「补删云端 (N)」按钮可以直接补救。
- **强制删除是第二条路，不是默认**：带 `{"force": true}` 时 `cloud_failed > 0` 也照删，返回值 `forced=true` + 真实的 `cloud_failed`，事件尾注写「强制删除，N 项云端副本要你自己去删」。前端只在收到 **409** 时才弹「强制删除 / 取消」（`askForce`），取消就什么都不做、任务原样留着。
- **每次点删除都真跑一遍清理，不许提前置灰**：`api()` 抛的错现在带 `error.status`（`src/web/common.js`），409 才走强制删除那条分支。之前那版把弹框确认键按「库里有 cloud_state=failed 的条目」置灰，等于不给用户再试一次的机会——用户的原话是"每次点击删除都需要走一次清理云端逻辑，清理失败就让用户自己选强制删除"。
- **连不上 ≠ 已经删掉**：`_cleanup_cloud` 在 `openlist.remove` 失败后会 `stat` 一眼，只有 stat 也报「不在了」（`_looks_gone`：`not found` / `不存在` / `已删除` 等字样）才算清干净；`连不上 OpenList`、401、没权限一律仍算失败。分享任务的 `list_dir(transfer_fid)` 同理。别图省事把"任何异常"都当成功——那会在网盘掉线时把任务删掉、副本还留在盘里。
- **停 aria2 要认 `paused`**：任务级暂停之后 `poll()` 会把在途条目写成 `paused`，只认 `INFLIGHT_STATUSES`（linking/queued/downloading）就会漏掉它们。所以 `STOP_STATUSES` 把 `paused` 也算进去；已经暂停的条目在 `_pause_aria2` 里直接计数、不再按一次。
- **`pause` 报错不算失败**：`aria2.forcePause` 抛错通常意味着「它刚好下完」或「外面已经把它删了」——这两种情况 aria2 里本来就留着一条记录，算痕迹不算失败。只有套件连不上（被删掉/改名）才记进 `aria2_failed`，否则删一条正常下完的任务都会报错。
- **清云端分两种**：分享任务删整个转存目录（`transfer_fid`，连"转存了但没下完"的副本一起清）；转存目录号没了（老数据、上次已清过）就退回去逐个删 `cloud_fid`，别留孤儿。挂载盘任务只在 `delete_after == "cloud"` 时补删已下完的原件，其它情况云端一个字节都不动。
- **aria2 侧的失败仍然只报不拦**：连不上套件只记 `aria2_failed`，账照删，页面上提示「N 条没暂停」。
- **事件只能记全局**：`delete_job` 之后 `job_id` 已经不存在了，`store.event(..., job_id=job_id)` 会写出一条查不到任务的孤儿事件，所以那条「任务已删除：…（暂停 N 条留在 aria2 里，云端清掉 M 项）」不带 `job_id`。
- **删任务和 tick 抢文件**：purge 与调度在同一个事件循环上交错。tick 拿着旧快照 `await add_uri` 时任务被删，提交回来的 gid 会成为一条没人追踪的下载（文件自己下完）。所以 `Worker._deleting` 记着"正在删的任务"：`schedule()` 跳过它们，`_submit()` 在 `add_uri` 之后复检（任务在 `_deleting`、或这一行已经没了、或被改成 `cancelled`/`deleted`）→ 立刻 `remove`+`remove_result` 再 return。
- 界面上**没有**「取消任务」这个按钮：能恢复的停手只有「暂停 ⇄ 继续」，不可恢复的清账只有「删除任务」。
- **删除整条任务必须过页内弹框**（`index.html` 的 `<dialog id="purge-dialog">` + `askPurge(job)`），不许用浏览器原生 `confirm()`：用户勾过「禁止此页面再创建对话框」之后 `confirm()` 直接返回 false，删除就点不动了（反过来也可能一点就没）。弹框只 resolve `{ok}`，云端那一条按任务类型现写（`#purge-cloud`）。
- **危险动作只有一个颜色来源**：逐文件的 ✕ 和任务级「删除任务」都取 `--danger` / `--danger-line`（`.btn-mini.btn-x` 与 `.btn-danger` 写同一组变量），别单独给某个按钮调色，否则两个红会不一样。

## 任务日志：每个任务一份文件，任务删了它留着

- 写入点只有一个：`Store.event()`（`src/server/pandl/infra/db.py`）写完数据库那行事件后，顺手 append 到 `{logs_dir}/jobs/{job_id}.log`；`Store.create_job()` 另外写第一行「建立任务：名字（盘 子目录 / 分享 → 转存）」。所以**凡是走 `event(job_id=...)` 的步骤都自动有日志**，不需要在每个业务点再补一次。
- `job_id` 为空的事件（启动、设置保存、删除任务后那条收尾）只进数据库，不进任何任务文件——别往某个随便挑的任务日志里塞全局话。
- 文件名用任务 id 不用名字：名字是给人看的、还可能被删了重建，id 才是稳定锚点（日志里第一行写着当时的名字）。
- 任务删掉之后日志文件**不删**（`store.delete_job` 只动数据库），`GET /api/jobs/{job_id}/log` 也不查库、直接读文件——病历不跟着病人一起烧。
- 日志目录跟着设置走：`cfg.logs_dir`（`conf/pool.yaml` 或设置页的 `logs.dir`），`AppState.rebuild()` 里会 `store.set_logs_dir()`，改完不用重启。
- 写日志失败（磁盘满、目录没权限）只当这一行没写，**不许抛出去**：日志的价值再高也不能把下载搞挂。

## 进程日志：按天切、按天数留

- `pandl.infra.logsetup.setup()` 在 `server.main()` 里调用：装一个 `TimedRotatingFileHandler(when="midnight", backupCount=logs_keep_days)` 到 root，再把 `sys.stdout` / `sys.stderr` 换成"一行一条日志"的 `_LineWriter`。服务一般用 nohup 挂着跑，没人看终端，print 不落到文件等于没写。
- uvicorn 自带的 `uvicorn` / `uvicorn.access` / `uvicorn.error` 三个 logger `propagate=False`，光装 root handler 抓不到它们的行，所以 `uvicorn.run(log_config=logsetup.uvicorn_config(...))` 把这三个也指到同一个文件。
- 保留天数 = `logs.keep_days`（设置页「进程日志保留（天）」，默认 15）。**任务日志不按这个天数清**：它的生命周期跟任务走，不是"日志文件"而是这个任务的病历。
- 目录不可写时 `setup()` 返回 `None` 并且**不动** `sys.stdout`：宁可没日志，也不能让服务起不来或把输出吞掉。

## 重启：按记录的状态接着跑

- `lifespan` 里先 `state.worker.recover()`、再 `await state.worker.refresh_statuses()`，最后才起 tick 循环。
- `recover()` 只修一种死状态：`linking`（取直链走到一半进程没了，这一行既没有 gid、又不会被 `schedule()` 选中）→ 放回 `pending`，各任务记一条「服务重启：N 个取链中的文件回到待下载」。**其它状态一律不动**，用户按的暂停保持暂停。
- `refresh_statuses()` 是重启后**立刻**按 aria2 的实况纠正一遍库里写的 `queued` / `downloading` / `paused`（只是抢在第一个 tick 之前，不是唯一的核对点——平时 `poll()` 每轮 5 秒也会逐个问，见上面那条）：aria2 说下完了就走 `_verified`（连带清云端）、说被暂停了就写 `paused`、说在跑就写 `downloading`、说 waiting 就回 `queued`；aria2 根本不认这个 gid 才写 `removed` + 「aria2 里已没有这个任务」。它把状态落库的逻辑抽成了 `_sync_from_task`，`poll()` 现在是同一个函数，两边不会各写一套。**aria2 连不上就整轮跳过**（不把一批条目改成失败，那只会让用户困惑，交给下一轮 tick）。
- `queued` / `downloading` 不改成 `pending`：aria2 那边还认这个 gid 就接着报进度；不认了才标 `removed`。别偷偷把它们改成 pending——盘上可能已经有一半文件，重投会覆盖或重下。
- 提醒用户的那句话留给界面：任务卡状态灯与条目的错误列已经说清"为什么停了"，不用在启动时替用户按暂停。
- `_share_cache` 按 **`任务 id:分享 id`** 缓存，并且每轮 `tick()` 清空：一个任务一次 tick 里只解析一次分享，换个任务、或者重启后接着跑，都会重新解析一遍、拿到新的 share token。

## 分享的树按「建任务时存下的清单」画

右侧那棵树的数据来源是 `/api/jobs/{id}/share`，它**只读任务里的 `jobs.share_files` 快照**（建任务时读到的那份 `{title, files[]}`，含 `rel_path/name/size/share_fid/share_token`），不发任何请求：

- 轮询、切任务、反复打开详情都不会去打夸克——分享是别人的页面，不该被后台一直翻。
- 分享后来多了文件、或者想重看一遍，用树上方那个「刷新清单」：`POST /api/jobs/{id}/share/refresh` 重新 `job_share_files()` 读一次并覆盖快照，界面立刻按新清单重画。
- 老任务没有快照（`share_files='[]'`）时接口回 `stale: true` + 一句「点『刷新清单』读一次」，树是空的，但按钮在。
- 分享里有、任务里没登记的文件标 `missing`（**不写状态字**，只表示这行能勾）；勾上提交 `/api/jobs/{id}/pick` 时后端**按快照**补登记（`add_share_entries()`），快照里没有的路径回 400 并提示先刷新。
- 反过来，任务里有、快照里没有的文件不上树——不凭条目表臆造分享结构。

## 分享的目录树是本地拼出来的

- `walk_share()` 只回扁平文件列表；树是 `/api/shares/inspect` 里用 `rel_path` 分段拼的（`share_tree()`），不额外请求网盘，也就不存在"展开一层再拉一次"的延迟。
- 上限仍是 2000 个文件（`items` 与 `tree` 同一批），超出部分在建任务时由服务端 5000 上限兜。

## 「待选文件」不是一个新状态：它就是 paused + await_pick

- 新建任务时带 `pick: true`，服务端写两样：`jobs.await_pick = 1` 与 `paused = 1`。调度器原来就跳过暂停的任务，
  所以「先别下、等我勾」不需要第二个状态机；`schedule()` 里另加了一条 `if job.get("await_pick"): continue`，
  防的是「继续」把 `paused` 清掉、而 `await_pick` 还在的那种半开状态。
- 勾完 `POST /api/jobs/{id}/pick {paths}`：没勾的条目写 `skipped`——只是「这次没勾」，不是「删」，
  所以不进调度、不算进度、界面上一个字都不标（别复用 `deleted`，那是逐行 ✕ 的终态，界面上叫「已删」，
  两个意思混在一起用户就看不懂了）。然后 `await_pick=0, paused=0`。对还没选的任务点「继续」等于"全都要"——清掉 `await_pick` 就行。
- 老库里这两种情况都写的是 `deleted`，开库时按事件分一次：✕ 会留一条「删掉这一行：…」（带 `entry_id`），
  挑文件丢弃只记一条汇总事件。`Store._migrate` 里那条 UPDATE 幂等，跑过的行不再匹配。
- 前端那棵树是拿 `/api/overview` 里的 `entries` 现搭的，没为它单开接口。**根上直接挂文件的情况要单独走一遍**：
  `buildPickTree()` 把根级文件放在 `root.files`，如果只递归 `root.children`，整棵树会是空的（挂载点本身就是平目录时全是这种）。
- 勾选只改节点属性（`checked`/`indeterminate`/`hidden`），只有「换了任务」或「条目数变了」才重搭 DOM，
  所以几千行的树勾起来也不卡；`--depth` 走行内 `style`，`--pick-base` / `--pick-step` 和 `--depth: 0` 的默认值必须在
  `:root` 里给（`tests/test_theme_css.py` 要求所有 `var(--x)` 都能在暗色 `:root` 找到）。

### 下载顺序：按路径排，不是按库里的顺序

- `entries` 表自己只按 `created_at, rowid` 给（入库序，`id` 是随机串排不了）。真要用顺序的地方
  都过一遍 `infra/ordering.in_path_order()`：`Worker.schedule()` 挑提交对象时、`GET /api/overview`
  列文件时。语义照 `quark_auto_download` 的 `full_path_sort_key()`：`tuple(part.casefold() ...)`，
  分段比，一个目录下完再下一个。
- 以前是 `ORDER BY size ASC`（小文件先下），一批剧集就变成「一会儿这个目录、一会儿那个目录」。
  改顺序时动的是这两处调用方，**别再去改库里那条 SQL**——那里多一个隐含顺序，下一个读代码的人又要猜。
- 容量闸已经整个删掉了（`max_batch_gb` 不存在，见 [`todo.md`](todo.md)「还没遇到相关问题」）：
  一轮里待下的文件按路径序**全部**递出去，没有「窗口」也没有「超大文件单独放行」这套特例。
  要收总量就让 aria2 自己收。

### 并发归 aria2，本项目只管递和看

- **「正式环境永远只有两个文件在下载」是因为 `pool.max_parallel` 当成了并发窗口**：`schedule()` 里
  `if count >= max_parallel: break`，本地最多只放两个出去，aria2 那边再宽也只能跑两个。
  现在这条闸没了：同时跑几个是 aria2 的 `max-concurrent-downloads`（飞牛上 5），本项目只负责
  「按路径顺序递」＋「盯进度」。`max_parallel` 这个字段**整个删掉了**——留一个「每轮递几个」的旋钮
  只会让人以为那是并发，最后还是要回来查为什么只有两个在跑。
  照 `quark_auto_download` 的 `_download_submit_tick()`：它的 docstring 明写「不因已有 downloading 而提前停止」。
- **递太多会把 aria2 的队列撑长，所以留了排队阈值**（名字跟 quark 一样：排队暂停阈值 / 排队恢复阈值，
  对应 `pool.queue_pause_threshold`（默认 200）/ `pool.queue_resume_threshold`（默认 100））。
  `_aria2_saturated()` 读 `aria2.getGlobalStat` 的 `numWaiting`：到暂停阈值就 break 掉这一轮，
  回落到恢复阈值以下再放开——**滞回**，否则排队数在阈值上下飘时会一轮开一轮关，日志刷屏。
  两个事件都挂在被挡住的那个任务身上（`job_id=`），用户在该任务日志里就能看见为什么没动。
- 查不到排队数（RPC 抖断）时按「照常提交」处理，只 warn 一次：排队数是优化，不是正确性，
  不能因为它抖一下就整队停住。
- 排队数**一轮 tick 只问一次**（`_queue_checked`），否则一百多个文件就是几百次 JSON-RPC；自己刚递了
  20 个过去时（`_queue_submitted`）再问一次，免得一口气把队列灌过头。
- 只剩排队阈值这一道闸。按体积收口的 `max_batch_gb` 已经删了：大文件并发跑反而更快，
  而不同网盘该给多大也没法用一个全局数字表达，真要限就让 aria2 限。
  **改并发先看 aria2 那边的 `max-concurrent-downloads`，别在本项目里再写死一个数。**

### 树一直在，而且「开始下载」之后还能往里加

- 详情里的目录树不按 `await_pick` 显隐：`await_pick` 时它是「勾什么下什么」，之后它是「还能把哪些加回来」。
  隐藏只看一件事——`job.entries.length > 0`（还没登记到文件就没有树可画）。
- 同一个接口管两件事：`POST /api/jobs/{id}/pick` 在 `await_pick` 时是挑文件（没勾的写 `skipped`），
  之后是**追加**——只把 `skipped` / `deleted` 的条目改回 `pending`（`attempts=0, next_try_at=0, error=""`），
  `pending/queued/downloading/verified` 一律拒（400「只有「已略过」的能加回来」），否则手滑就能把下完的再下一遍。
  任务已经 `completed/failed/cancelled` 时追加还要把任务拽回 `running`，不然调度器一眼就跳过它。
- 两种模式前端都默认**一个都不勾**（2026-12-01 起挑文件模式也不再预勾，用户要求「自己选」）：否则一进详情满地勾，点一下就全加回队列；没勾的直接点「开始下载」会提示先勾文件。
- 已经在任务里的行（`pending/queued/linking/downloading/verified/cleaned` 等等）**勾上、但不用 `disabled`**：
  浏览器会把禁用态的勾画成**灰色**，跟别的行的蓝勾对不上（用户一眼就看出来了）。现在写的是
  `checked data-locked="1" aria-disabled="true" tabindex="-1"` + CSS `.pick-check[data-locked] { pointer-events: none; }`，
  `change` 处理器里还有一道兜底（被点到就还原成勾上）。`pickFileHtml()` 直接写进 HTML，避免第一帧闪一下空框；
  「能不能勾回来」只看三种状态（`skipped/deleted/missing`，见 `ADDABLE`），两边用的是同一个常量。
- **目录那一级的框同理**：整条目录的叶子全在任务里时也走 `data-locked`，绝不留 `disabled`
  （`box.disabled = !allMine && leaves.every((path) => !pickable(path))`）——否则展开看到的目录还是灰勾。
- **「本来就在任务里」和「这次刚勾上」要能一眼分清**，两者都是蓝勾，只靠颜色不行：
  `data-locked` 的勾外面多一圈 2px 光晕（`.pick-check[data-locked]:checked { box-shadow: 0 0 0 2px rgb(var(--accent-rgb) / .45); }`）。
  本机用 headless Chrome 截图 + 逐像素量过：带光晕的勾占 17px 宽、多出约 130 个淡蓝像素，普通勾只有 13px，实心色完全一致。
- 目录默认**全折叠**：`pickState.closed` 初始化成 `new Set([...dirs.keys()].filter((path) => path))`，`pickDirHtml()` 渲染时就把
  `pick-children` 带上 `hidden`、箭头写 `▸`，不是先展开再靠 `sync` 收起来。
- **树顶那一行「全部文件」就是全选**（分享链接里有 4 个顶级目录时，用户不想点四次）：它是真正的根节点
  （`path` 为空串），不是给 `.pick-base` 信息条加个框。三个坑连在一起：
  ① `register()` 里**根也要 `dirs.set(node.path, leaves)`**（空串 key），否则那一行拿不到叶子、勾了没反应；
  ② `change` 处理器必须用 `box.hasAttribute("data-dir")` 而不是 `if (box.dataset.dir)`——空串是假值，点根什么都不会发生；
  ③ `closed` 初始化要跳过空串（`filter((path) => path)`），否则根自己也被折叠，
  「全部文件」下面一片空白。计数（`N 个目录 · M 个文件 · 大小`）从 `.pick-base` 挪到了根行，别在两处各写一遍。
  根行 `position: sticky; top: 0`，树滚到哪儿都能一次全选/全不选。
- 新建分享任务时**目录结构不在建任务那次请求里读**（`start_share_load()` 扔到后台）：请求只要登记任务，
  否则 `walk_share` 的几秒全卡在表单上。`GET /api/jobs/{id}/share` 多回一个 `loading`（正在读）和 `message`
  （读挂了的原因，存在 `AppState.share_errors` 里）；前端 `loadSharePanel()` 见到 `loading` 就每秒重问一次（最多 60 次），
  树为空时那句提示分「正在获取目录结构… / 读不了的原因 / 真没登记到文件」三种，**它也算进 DOM 重搭的 sig**——
  不然那句「正在获取目录结构…」永远不会被换成读完的树。
- 后台读清单也会给任务补 `share_root_fid`：分享链接指到子目录时，转存得用同一个根，缺了文件对不上。
- DOM 的重搭条件是 `${job.id}|${mode}|${entries.length}|${空树提示}`，条目数没变时状态照样在变（`deleted` → `pending` →
  `downloading`），所以 `paintPickPanel` 在 sig 命中时**要把每条 entry 的 status 抄回 pickState** 再 `syncPickPanel()`：
  漏了这一步，加回去的行会一直挂着旧状态、勾选框还亮着（本机实测踩过）。
- 行内小状态只在追加模式显示；挑文件模式所有行都是「待提交」，没必要占一行地方。

### 日志放进详情，但别让它变成第二个轮询

- `GET /api/jobs/{id}/log?tail=N`：只回末尾 N 行（`lines` 是总行数，`truncated` 说明截没截）。不带 `tail` 时行为不变（回全文，给弹窗用）。
- 前端只在**展开**时读，展开着 4 秒最多一次，折叠着一次都不拉；`pre` 自己滚（`max-height: 15rem`），不撑高详情。
- 日志标题行整行可点，里面那个「完整日志」按钮要**先于**标题的处理被认出来（`[data-log="full"]` 放在最前面），
  否则点按钮会连面板一起折叠。

## 夸克在 OpenList 那条路上没有 302 直跳

OpenList 官方说明：夸克网盘因限速问题只能走本地代理。落到本项目就是：`/薛成韵-夸克网盘` 这条存储即使关掉「Web 代理」，也不该指望拿到 `/d/` 直跳地址（A2 不成立），要到链只有两条路 —— 本项目直连（A1，`via=quark`）或 OpenList 转发（`/d/` 后面是代理时，`via=proxy`，全部字节经 `192.168.1.100:5255`）。
2026-11-29 用 1 KB 探针文件验过：`fs/get` 的 `raw_url` 是 `/p/…?sign=`，`Range: bytes=0-1` 回 `206`；同一时刻 `/d/` 也是 `206`（被本地代理接住，不是 302）。

## 登录成功 ≠ 立刻能下

四家（夸克 Cookie、阿里 `refresh_token`、天翼扫码会话、移动 `authorization`）都已有直连适配器，
但**直连要自己在网盘页那一行勾上「本项目」**：默认是「OpenList」，即使凭据存好了也不会被用。
所以「登录成功了但任务还是走 OpenList」先去看那一行的下载链接提供方，不是 bug。

## 每种盘只摆它真会用的凭据

阿里云盘**没有**要用 Cookie 的地方（OpenAPI 认 `refresh_token`），天翼/移动的 Cookie 本项目也还没读
（它们的下载走 OpenList 那条存储自己的凭据）。所以「网盘账号」里那一列叫**凭据**，
按网盘只显示一样：夸克 Cookie、阿里云盘 `refresh_token`、其余「还没接」；弹窗里同样按网盘只摆一组字段。
摆了空输入框就会有人认真填进去，然后没人读——这比不显示更糟。

## 网盘页两块各管一摊，别再把 Cookie 塞回挂载设置

上面「OpenList 挂载」是 OpenList 的事实（有哪些挂载、容量多少、目录里有什么），下面是「网盘账号」——本项目自己的凭据（Cookie、直连）。
混在一起的后果不是「不好看」，是用户根本不知道该修哪边：他以为在配 OpenList，其实在填自己项目的 Cookie。

- 挂载设置弹窗（`#drive-dialog`）不许出现 Cookie / 直连的输入；那两样只在 `#cookie-dialog` 和账号的行里改。
- **标题不带编号**：两块就叫「OpenList 挂载」「网盘账号」，不要写 ①②——编号是设计稿的脚手架，留在界面上像半成品。
- **两块都能加，按钮各归各块**：加挂载的按钮长在「OpenList 挂载」的标题栏里（和「重新读容量」并排），加账号的长在「网盘账号」的标题栏里——**不要**把它们放到两块外面的页头/面包屑那一行，那样它看起来不属于任何一块。账号只能挂在某个挂载上（后端就是按挂载存的），所以弹窗里必须选挂载；没进下载池的挂载，保存时连挂载一起加进来。
- **标题行只写路径，不再叠一遍「OpenList 挂载」**：原来标题行写「OpenList 挂载」，下面另起一行面包屑写「全部 OpenList 挂载 / 薛成韵-阿里云盘」，同一个词出现三次。现在标题行的内容就是当前路径本身（`#crumbs` 直接坐在 `<h2 class="ol-path">` 里）：根上是「OpenList」，进到盘里是「OpenList/薛成韵-阿里云盘」。教训：页面上同一个概念不要既当块标题又当面包屑根，挑一个位置写就行。
- **进了目录就收起整层的东西**：在某个挂载里翻文件时，「+ 添加挂载」和「重新读容量」都是挂载列表那一层的事，一起收起来；下面「网盘账号」整块也收起。回去的路就是标题行的「OpenList」，别用 🏠首页 那种花哨标签，也别让人只能刷新页面。
- **「重新读容量」刷完要回到当前这一层，不是回到某个叫 `path` 的变量**：处理器原来写的是 `openPath(path)`，而模块里只有 `cur`
  （`openPath(p)` 里 `cur = p`），于是每次点都抛 `ReferenceError: path is not defined` 被 `.catch` 接住、弹成一个看不懂的 toast。
  现在：按钮先禁用并写「读取中…」，`await Promise.all([refresh(), loadMounts()])` 之后再 `openPath(cur)`，成功给一句「容量已重新读取」。
  教训是**处理器里别凭印象引用变量**——没有类型检查，拼错一个名字就是运行期报错；这种地方顺手加一条静态断言（`test_refresh_capacity.py`）。
- 一行一个挂载，不是一行一个 Cookie：一块盘（一个挂载）对应一份凭据；真需要多份时再做列表，不要先摊成多行。
- Cookie 那一格必须说出来路（自填 / 借 OpenList / 未填）——不说来路，用户看到有值会以为是自己填的，出事时找错地方。
- 两个「测」按钮：挂载齿轮里的叫 `测试 OpenList 取直链`（明说经过谁），网盘齿轮里的叫 `测试取直链`（用哪张凭据由它所在的那一行说，不再写进按钮）。

## 撞上单个任务上限：弹框，不是 toast

`walk()` 到 5000 个文件就停，后端只回 `truncated: true`。这件事不能只说一句会自己消失的 toast——用户会以为勾中的都排上了，过几天才发现少了一大半。

- 后端在 `truncated` 时一并给出 `limit`（`LIMIT = 5000` 只在这一处），页面不许自己再写一遍数字；
- 两个建任务入口（网盘页多勾、任务页「按路径建」）都在 truncated 时调 `common.js` 的 `notify(...)`：一个 `.confirm-dialog`，只有"知道了"，关掉时不改变任何状态；
- `notify` 只在第一次调用时建 DOM，之后复用；`close` 事件（含 Esc）一定 resolve，否则调用方的 `await` 会永久挂着。


## 分享票据会过期

- 夸克分享里的每个文件带一个 `share_token`（`sharepage/detail` 给），**几分钟就失效**；拿建任务时存下的旧票据去 `sharepage/save` 会被明确拒绝（HTTP 403，不是 code 错误）。
- 所以每次转存前都重新 `share_token` + 重新 `walk_share`，按 `rel_path` 找回这一条的新票据并写回库里；一次 tick 内用 `_share_cache` 复用，避免一个任务几十个文件各读一遍。
- 症状对照：`403` + 立刻用新票据就成功 ⇒ 票据过期；一直 403 且新票据也失败 ⇒ Cookie 或账号问题。

## 错误文案

- **原始报文别直接抛给用户**：夸克的 `code/message` 会原样到页面上（"空间不足，无法转存"），用户看不出该做什么。所有来自外部接口的失败先过一遍 `explain_quark_error(message, code, status)`，命中关键词就补一句可操作的话；认不出来的保持原文，不要编。
- **报错要说"然后呢"**：`空间不够 → 清回收站或换盘`、`被限流 → 等几分钟`、`分享失效 → 回浏览器重贴链接`、`Cookie 过期 → 齿轮里重填`、`代理 403 → 给存储开 Web 代理`。这五类是实际遇到过的，新增一类就顺手加一条。

## 夸克分享不转存取直链（B5 实验结论）

- 端点确实存在：`POST https://drive.quark.cn/1/clouddrive/file/share/download`，body `{"fids": [share_fid], "pwd_id": <share_id>, "stoken": <stoken>}`，**200 且直接回 `download_url`**，不需要 `sharepage/save`（所以理论上不占配额）。
- 但那条地址取不到内容：`*.pds.quark.cn` → `403 RequestDeniedByCallback: require login [auth expired]`；`*.drive.quark.cn` → `412 Precondition Failed`（Tengine）。试过：带/不带 Cookie、`Referer` 指分享页、浏览器 UA、`Sec-Fetch-*`、`Range` 各种形态、HTTP/1.1 与 HTTP/2、无头 Chrome 直开 —— 全部被拒。
- 用户网页端实测（2026-11-28）：在分享页点「下载」，文件直接进了自己网盘（落在 `alist共享/B ハ佡/`），没有直链下载 —— 官方路径就是「先保存」，这条格作废。
- 顺带记下这个夸克账号的实况（`GET /1/clouddrive/member`）：`member_type=NORMAL`（免费）、`secret_total_capacity=10737418240`（10 GB）、`use_capacity=11028114005`（≈10.27 GB，几乎占满）、`video_save_to_remains=2`（视频转存只剩 2 次）、`file_save_to_remains=200`。→ 免费账号容量小、视频转存次数有限，转存大文件前要留余量；我们的「下完立刻删副本」不只是省空间，是必需。
- 对照：把文件转存到自己盘，再用 `POST /v2/...`/`file/download` 拿到的 `pds` 直链，用 `Cookie + Referer + UA` 能正常下（B4 实测 1.19 GB）。结论：分享直链的签名绑在「分享页访客会话 / 会员下载权限」上，普通 API 会话用不了；要做只能从浏览器会话里取，或有官方门户的分享下载接口。

## OpenList 取链

- **A2 怎么验**（OpenList 给链，不经过本项目）：`PUT /api/fs/put`（header `File-Path: <urlencoded 绝对路径>`）往挂载根传一个几十字节的假文件 → `POST /api/fs/get {path, refresh:true}` 拿 `raw_url` → 带返回的 `header` 发 `Range: bytes=0-1023`，回 `206` 且 `content-range` 对得上就算通；再建一条真任务看条目 `via=direct`。2026-11-28 用这法子验过天翼（个人云 + 家庭云，`media-*.qh6oss.ctyunxs.cn`）和移动（`ykj-eos-*.cmecloud.cn`），两家都不需要额外 header，`fs/get` 的 `sign` 有值。
- **别把「要额外 header」当默认**：阿里/夸克走 `fs/get` 回的 `header` 是空的也能下；反倒是我们自己调网盘 API 换来的直链（A1）才需要 `Referer`/UA。

- **`/d/` 不等于「流量过 OpenList」**：带 `?sign=` 的 `/d/` 只是 302 跳到存储 CDN，客户端直连 CDN；真正转发是 `/p/`。所以 `via` 不能只按“主机是 OpenList”判断——要先看路径前缀（`/p/` = 代理，`/d/` = 直链），`_via_of()` 就是这么写的。
- **`/p/` 需要存储侧开「Web 代理」**：没开时上游回 403（带 sign 也 403，sign 错才是 401）。提交任务前先用 `Range: bytes=0-1` 探一次，把 403/302 翻成「给这个存储打开 Web 代理」这种能操作的话，而不是把 403 丢给 aria2。
- **别让代理静默降级**：用户勾了代理就是要流量过那台机器；不通时宁可让任务失败并说明原因，也不要偷偷改回直链。
- **OpenList 自己可能就把 `raw_url` 给成 `/p/` 地址**：有些存储（夸克常见）开了 `web_proxy`，`fs/get` 回的 `raw_url` 就是 `http://<openlist>/p/<编码路径>`。这时流量本来就是过 OpenList 的，按 host 判一下（`pool/pipeline.py` 的 `_via_of()`）记成「代理」，也别再把网盘 Cookie 递给 aria2——那是给 OpenList 的多余泄漏。
- **刚转存/刚上传的文件要带 `refresh`**：OpenList 有目录缓存，新文件不进缓存时 `fs/get` 直接 `object not found`。`get_link(path, refresh=True)` 让每个父目录每轮 tick 只刷一次（`Worker._ol_refreshed`），既保证看得见，又不至于每文件刷一遍。

## aria2

- **JSON-RPC 的错误也是 HTTP 400**，body 里才有 `{"error":{"code":1,"message":"GID ... is not found"}}`。先判状态码会把有用信息盖成"地址是不是漏了 `/jsonrpc`"。已改成先解析 body。`tellStatus` 靠 `"not found"` 字样识别"任务没了"，这句判断必须在。
- **`entry["aria2"]` 可能是空串**（提交时用的是默认套件），`aria2s.get("")` 取不到客户端，删除任务时 aria2 里的任务就摘不掉。所有按名找客户端的地方都要回落到 `cfg.default_aria2`；`web/common.py` 的 `job_aria2()` 统一做这件事——条目记了套件就用它，没记、或那套已经改名/删掉（条目里残留 `NAS2` 这种旧名）就退回默认套件。
- **逐文件的按钮只动自己那一行**：`pipeline.entry_action(worker, entry_id, action)` 支持 pause/resume/retry/delete，路由是 `POST /api/entries/{id}/{action}`。暂停/继续要碰 aria2（`forcePause`/`unpause`），重试只是把条目改回 `pending` 并清 `gid`/`attempts`/`error` 让下一轮 `schedule` 现取链接；`delete`（界面上的 ✕）= 还挂在 aria2 里的先 `forcePause`（任务和进度都留着当痕迹），然后状态写 `deleted`——**不 `remove`、不 `remove_result`**，对 aria2 只写 `addUri`/`forcePause`/`unpause` 三件事。**界面永远不删文件**：盘上下的和云端那份都不动，池也碰不到远端那台机器。状态对不上就 400（`只有排队中或下载中的文件能暂停`），前端也按状态置灰，别指望后端兜住所有误点。
- **`removed` / `deleted` 既不算完成也不算待办**：`removed` 是 aria2 里没了（别处删掉、aria2 重启），可见、可重试；`deleted` 是用户点了 ✕，界面不再显示、也不能重试（否则会变幽灵条目）。`_refresh_job` 里「已完成 + 这两类 == 全部」算 `completed`，否则任务会永远卡在「进行中」；`paused` 则算"还没干完"，任务仍是 `running`。
- **失败退避为 0 时状态会一闪而过**：同一 tick 里 `poll` 标 `retry`、`schedule` 立刻又重投成 `queued`，界面上根本看不到失败。已加"本轮刚失败的条目本轮不重投"。
- **状态以 aria2 为准**：`poll` 会把 aria2 的 `paused` 写回条目（`db.STATUS_PAUSED`），页面上的「继续」才有东西可点；页面里点「暂停」也是走 aria2（`forcePause`），不是只改库里的字段——只改库，下一次 poll 就会被 aria2 的真实状态盖回去。
- **`poll()` 要问三种状态，少一种就漏**：`queued` / `downloading` / **`paused`** 全都在 `store.list_entries(statuses=...)` 里。只问前两种是踩过的坑：在 aria2 面板里手工把任务停掉再放开，池完全看不见——恢复了的永远显示「已暂停」，暂停了的还一直显示下载中。文件从提交给 aria2 到它下完，这一段的状态只能以 aria2 为准。这条在真 aria2 上验过：建一个停着的任务 → 池认 paused → 在 aria2 侧放开 → 池变 downloading → 再手工暂停 → 池回 paused → 在 aria2 侧直接删掉 → 池写 removed。
- **暂停的条目遇到问题要"轻"处理**：`paused` 的条目查不到（套件被删、aria2 连不上）就 `continue`，别写成失败——它本来就没在跑，写成失败只会让人以为文件坏掉了；只有 aria2 明确说"不认这个 gid"才走 `_mark_gone()` 写 `removed`（可见、可重试，不自动重投）。

## OpenList / 网盘

- **"体检"只证明一件事**：它发 `Range: bytes=0-0` 读 1 字节，能证明"直链可用且支持 Range"，**不能**证明 aria2 真能把 5GB 下完（限速、风控、分段上限都在后面）。它的用途只是快速排除"链接/请求头不对"。
- **健康检查的 POST 用的是页面上还没保存的值**：方便"先试再存"，但不代表已生效的配置；保存后才会 `rebuild` 客户端。所以设置页那个「测试」按钮和顶栏 OpenList 灯测的不是同一份配置，两处都保留是有意的。
- **容量要带 `refresh`，否则读的是旧账**：`/api/fs/list` 不带 `refresh` 时给的是 OpenList 上次问存储时的缓存。
  实测：在夸克网盘里删掉一批文件后，缓存里还写「已用 6.1 GB」，带 `refresh` 再问就是 11 MB（和夸克自己说的一致）。
  `mount_capacities()` 现在默认 `refresh=True`，刷新失败才退回缓存；调用方要「别刷」得显式传 `refresh=False`。
- **容量缺失不能当 0**：有总量、但 `used_space` / `free_space` 一个都没给时，`known` 保持 `False`——宁可让页面说「读不到」，
  也不能报「已用 0、可用满」，那会让池以为这块盘是空的。只给可用时用 `total - free` 倒推用量。
- **容量按 1024，而且后端只交字节**：OpenList 前端用的是 `formatBytes(bytes, 1024)` 保留 2 位小数，我们早期按 `1e9` 除，
  同一个挂载就出现「1019.0 GB」对「949.02 GB」这种对不上的场面（用户 2026-12-02 在飞牛 vol2、阿里、天翼三块盘上都撞到）。
  现在 `/api/drives`、`/api/openlist/list`、`/api/openlist/mounts` 里只给 `total_bytes` / `used_bytes` / `free_bytes`，
  页面统一 `fmtBytes(x, 2)`。**别在后端先化成 GB**：0.1 GB 再排版就是「102 MB」，而原始值是 71.00 MB（夸克 10.81 MB 会印成 0 B）。
- **按钮名字要带「哪条路」**：原来两个按钮叫「体检」「测试直连」，用户看不出区别（实测反馈：「体检两个字完全看不出来他是干什么的」）。
  现在叫「测 OpenList 取链」「测 Cookie 直连」，按钮上方一行说明各自测什么，结果区里也重复一遍走的是哪条路。
- **体检 ≠ 测试直连**：体检走 OpenList（列目录 + OpenList 取直链 + Range），测的是「OpenList 这条路通不通」；
  测试直连用 Cookie 直接打网盘，测的是「账号还能不能用」。两者故意分开：一方红一方绿，正好指出问题在哪一侧。
- **`/d/` 是"签名跳转"，不是"代为下载"**：`GET {openlist}/d/<路径>?sign=<票据>` 回 302 指向存储 CDN（阿里实测 `dl1-v6.aliyundrive.cloud`，跟着跳转能拿到 206 + `Content-Range`），所以字节流量**不经过** OpenList；真正由 OpenList 转发字节的是 `/p/`，而给不给 `/p/` 完全看那条存储开没开「Web 代理」：没开时强要 `/p/` 会 403（错 sign 是 401）；开了以后 `fs/get` 的 `raw_url` 直接就是 `/p/`，`/d/` 也一并被它接住（实测两者都 206、无 302）。所以本项目只按 `raw_url` 形态记账，不去改 OpenList 的配置。
- **`via` 看路径前缀，不看主机**：`/p/` 才是代理，`/d/` 只是 302 一跳——两者主机都是 OpenList 那台机器，只按主机判断会把 `/d/` 误记成「走 OpenList 流量」。`pipeline._via_of()` 先看 `raw_url` 的路径前缀。
- **内部标识（key）与网盘类型（provider）不能改**：`jobs.drive` 存的是 key，`pipeline.py:194/222` 用 `self.cfg.drives.get(job["drive"])` 找盘，而落盘目录里也有一层「网盘-子路径」（历史形状，见下一条）——改 key 等于让老任务找不到盘、已下的文件留在旧目录。`provider` 决定分享链接的路由（`drive_for(cfg, share.provider)`）和能不能直连（`drive.provider_code == "quark"`）。两者都在「从 OpenList 挂载里添加」时自动认定，界面只做只读展示；`_drives_patch` 收不到某个 key 会写墓碑把盘删掉，所以前端提交时 key/provider 必须原样回传。
- **`dest`（本地落盘目录）的算法只有一份**：基路径 + `job_slug`，与 `pipeline.entry_dir` 同源。**`job_slug` 就是任务名**（`pipeline.py:120` 的 `_path_part(job["name"])`），所以落盘是 `<基路径>/<任务名>/<rel_path 的父目录>/<文件名>`。
- **基路径怎么来（套件没填「下载目录」时）**：先调 `aria2.getGlobalOption` 读**远端 aria2 自己的 `dir`** 当基路径，再拼任务名——和 OpenList 网页端「发送到 Aria2」的做法一致（它也是先 `getGlobalOption`，读不到才退回 `/downloads/openlist`）。两边都拿不到目录时**当场判永久失败**并提示去设置里填，不要退回相对路径。
- **绝不发相对 `dir`**：aria2 对相对 `dir` 是**按进程 cwd 解析**的（容器里就是 `/`），不是相对 `--dir`；建不出来就报 `errorCode 18`「无法创建指定目录」（AriaNg 里显示「无法创建指定目录」）。2026-12-01 生产上「八仙」那条就是 `dest_dir` 为空、`entry_dir` 退化成裸的任务名 `八仙`，灰机 aria2 里 `dir='八仙'`（相对）→ 18。同一个 aria2 用绝对 `/downloads/t` 就下得动，对照很干净。
- **`aria2.getGlobalOption` 的 `dir` 会变**（`dir` 是运行期可改的全局选项），所以只在提交那一刻读、只用来拼这一次的绝对路径；**不要**在设置页把它探测出来展示，那会误导人以为它是固定的落盘目录。
- **任务名那层是必须的**：以前 `job_slug = f"{drive}-{subpath or 'root'}"`，同盘同子路径的任务共用一个 `quark-root/`，两个任务的同名文件会互相覆盖，也分不清哪些文件属于哪个任务。任务名唯一（建任务时查重，建好之后不能改），一层就够，不需要再套「网盘-子路径」。
- **所以任务名建好就锁死**（详情头只显示、`PATCH /api/jobs/{id}` 回 405）：路径在提交 aria2 那一刻按名字拼出来，名字能改就会让同一个任务的文件散到新旧两个目录，重试还会把已下的重下一遍。要换名字只能删了任务重建。

## 链接解析

- **移动云盘把分享 ID 放在 `#` 后面**（`/shareweb/#/w/i/<id>`），`urlsplit` 的 `path` 里拿不到，必须读 `fragment`；115 的旧链接还把提取码放在 `#password=`。这两家在 `shares.py` 里是单独写的，别顺手合并成一条正则。
- **链接识别 ≠ 能下载**：`shares.py` 只做本地解析（域名 → 分享 ID → 提取码），不发网络请求。识别之后能不能建任务由 `readiness()` 说了算：夸克分享现在能建（走转存），没有转存适配器的厂商仍然显示"识别到 X，暂不能建任务"。

## 夸克分享（P1：转存后下载）

- 分享里的文件有两个号：`fid`（在分享里的位置）和 `share_fid_token`（转存时要出示的票据）。`sharepage/save` 的 `fid_list` 与 `fid_token_list` 必须一一对应，少一个就"没有权限"。
- `sharepage/token` 拿 `stoken`，`sharepage/detail` 用它列目录；`pwd_id` 是分享 ID，`passcode` 是提取码。列目录用 `ver=2`，否则字段名不一样。
- **按需转存**：不要建任务时把整条分享转完——转一份占一份配额，容易先把盘撑爆。要下哪个文件才转哪个，下完立刻删副本。
- 转存结果在 `task` 里：`data.status==2` 才是成功，`save_as.save_as_top_fids` 是新文件号；`status==3` 是失败。
- 转存根挂在**OpenList 挂载点**对应的那个网盘目录下，再套一层可配置的「转存目录」，也就是 `<挂载目录>/<转存目录>/<任务名>/<原目录>`。转存目录是 `DriveConf.share_root`，默认 `pan_download`，在网盘齿轮里改。
- **重启对账靠两个标记，不靠 OpenList 的眼睛**：`entries.transfer_state`（`pending` → `done`）与 `entries.cloud_state`（`deleting` → `deleted`）是「加了文件」「删了文件」这两步的原子凭据。转存在 `save_share()` 之前写 `pending`、拿到文件号后一并写 `done`；删除在动手之前写 `deleting`、成功后写 `deleted`。启动时 `Worker.reconcile()` 只做两件事：没写 `done` 的，去转存根下面列一遍——副本在就把文件号补回来（**不再转一份**），不在就把 `pending` 清掉、下一轮照常转；写 `deleting`/`failed` 的，或者下载已完成但还没删的，再删一次（按文件号删，缺文件号就按路径删）。
- **对账不能用 OpenList 当眼睛**：天翼（189）驱动在刚转存完时，即使列目录带 `refresh` 也可能看不见新子目录——实测 2026-12-01：`_transfer()` 返回文件号后，OpenList `fs/list` 里 `Season 1` 是空的、`fs/get` 直接 `object not found`，而账号原生接口立刻能列出它。所以 `_adopt_transferred()` 走账号的 `walk_files(start=<transfer_fid>)`，不走 OpenList；这也是 B2/B3 取链会碰到 `object not found` 的原因（见 [`todo.md`](todo.md)）。
- **挂载名不等于云盘里的目录名**：本机 `/薛成韵-夸克网盘` 这条挂载实际指向夸克根下的 `alist共享`（OpenList 存储的 `addition.root_folder_id`）。所以落点只能按存储配置认（`OpenListClient.mount_root_fid()`），照挂载名的字面去建目录会建到账号根，在挂载里永远看不见。认不出来（存储被删 / token 不是管理员）就退回账号根，并写一条任务事件「转存落点退回账号根：<原因>」，别让它悄悄写错地方。
- 转存目录按**任务名**分。任务名因此必填、唯一、不含 `/ \ : * ?" < > |`——它就是网盘上的目录名；撞名等于两个任务往同一目录塞文件、删的时候互相拆台。
- 收尾只删 `<任务名>/` 这一级，**不要**删「转存目录」本身：别的分享任务还在用。名字建好不变，所以 `transfer_fid` 指的那个目录和任务名一直对得上。
- 转存副本是程序造的，不需要问用户要不要删；走的是夸克原生 `file/delete`（OpenList 那条路留给挂载盘的原件）。
- 分享任务要账号，不要挂载：`AppState.rebuild` 给"provider 是夸克且有 Cookie"的盘建客户端（不再要求勾直连），`share_account()` 拿第一个有 Cookie 的同 provider 盘。
- 同一个 `share_id` 只允许一个活动任务：两个任务会共用同一棵转存树，A 下完把目录删了，B 就取不到链。

## 阿里分享（P1：和夸克共用一套流程）

- **分享没有元信息接口**：`share_link/get_share_by_anonymous`、`adrive/v2/share_link/get_share_info` 这些全 `404`，分享网页又是 CSR（`<title>` 恒为「阿里云盘分享」）。所以标题只能自己造：分享根上只有一个文件就用它的名字（去掉 ≤8 字符的扩展名），否则写「阿里分享 <share_id>」。别为标题去请求网页。
- **票据时间尺度不同**：`share_link/get_share_token` 回的 `share_token` 有效期 7200 秒，比夸克的「几分钟」宽松，但流程一样——每次转存前重取、重 `walk_share` 找回 `share_fid`。
- **转存要看内层状态**：`POST /adrive/v3/batch`（`resource:"file"`、`requests[0].url="/file/copy"`、body 带 `file_id` / `share_id` / `to_drive_id` / `to_parent_file_id` / `auto_rename`）外层永远 HTTP 200，真正的结果在 `responses[0].status`（201 才算成）。`/adrive/v1.0/batch` 是 404；少 `resource` 字段会回 `ValidateException`。
- **列分享会限流**：`list_by_share` 连续翻页会撞 `TooManyRequests`（`code` 是空的、只有 message 里带 `rule:TooManyRequests`），所以 `_share_request()` 里按 1s / 2s / 4s 退避重试，不要拿 `code` 判。
- **直链要用裸客户端取**：转存出来的副本 `get_download_url` 给的是 `cn-beijing-data.aliyundrive.net` 的地址，取内容时只带 `Referer` + `User-Agent`（`download_headers()`）。带上 `AliyunClient` 默认那套（`Origin`、`x-canary`、`Content-Type: application/json`）或者多拼头，反而会被 CDN 403——排过一次「明明 206 却 403」的误判，就是拿 API 客户端的 session 去下文件。
- **删副本进回收站**：`POST /v2/recyclebin/trash`（`{drive_id, file_id}`）回 204（文件）/ 202（目录），空 body 不是错误；`_request()` 里先判空 body 再解 JSON。删目录会连带整棵。
- **落点靠 OpenList 认，别照挂载名拼**：和夸克一样走 `mount_root_fid()`，但阿里的驱动名在 OpenList 里有 `Aliyundrive` 与 `AliyundriveOpen` 两种（本机这份配置是后者），所以 `SHARE_DRIVERS` 里给的是**一组**名字；只写一个会静默退回账号根，任务事件里留「转存落点退回账号根」。
- **不转存取不到链**：老接口 `get_share_link_download_url` 已经 `410`，拿分享票据问 `get_download_url` 会被 `share_link` 权限组挡成 `403`（详见 [`pan_progress/aliyun.md`](pan_progress/aliyun.md) 的「B5 实测记录」）。别指望「省掉那份副本」。

## 移动分享（139）

- **分享接口和个人云是两套东西**：分享走 `https://share-kd-njs.yun.139.com/yun-share`，请求体是 `base64(iv + AES-128-CBC/PKCS7(紧凑 JSON))`（key 是 ASCII `PVGDwmcvfs1uV3d1`），header 只要 `x-yun-svc-type: 2` + `hcy-cool-flag` 那套，**不要 `mcloud-sign`**；个人云才要 `Basic` + `mcloud-sign`。把两边的 header 抄混会得到 `200000400`/`签名错误`。
- **分享树根是字符串 `root`**：`""` / `"0"` / `"/"` 都得归一成它，传错会得到空列表而不是报错。
- **转存返回的是 `data.taskID`（大写 ID）**，轮询 `queryBatchOprTaskDetail` 到 `taskStatus=2`；结果里 `contentList.idRspInfo[{srcId, rstId, reason}]` 直接给出新副本 fid，**不用**回目录按名字猜（同名时 139 会自动改名成 `<原名>_<日期>_<时间>`，猜名字必错）。
- **刚转存出来的目录 OpenList 看不见**：转存是拿 139 接口直接建的目录，OpenList 缓存里没有；只对最后一级父目录 `refresh` 不够（它按路径逐段解析，上层还是旧缓存，报 `failed get link: 资源不存在(00010010)`）。`pipeline._ol_warm()` 现在从挂载点往下逐级 `list_dir(refresh=True)`，同一目录一轮只刷一次。
- **分享清单里的字节数不一定可信**：`getOutLinkInfoV6` 的 `coSize` 偶尔会报小（实测一个 2.98 GB 的 mp4 被写成 `1466711`，而 CDN 回的 `Content-Range` 是 `bytes 0-0/2981883565`）。所以进度条、`已下 / 总量` 一律以 aria2 报的 `totalLength` 为准（前端 `entryTotal()`：`total || size`），清单里的 `size` 只在还没提交给 aria2 时用来看个大概。
- **分享直链是 S3 预签名，15 分钟过期**（`X-Amz-Expires=900`）：B5 不转存时 aria2 必须在这段时间内连着下完；断了就重试（会重新取链）。
- **不转存的取链 body 必须带 `account`**：`dlFromOutLinkV3` 里的 `account` 是自己的手机号（从 `authorization` 的 base64 里解），传空回 `200000400`。
- **分享的 401/403 也会触发刷新**：`_share_post()` 与个人云一样在 401/403 时 `refresh()` 后重试一次，别以为只有个人云会过期。

## 前端约定

- **弹窗打不开先看 `console`**：`<dialog>` 只有走到 `showModal()` 才会开。`openDriveDialog` 曾经遍历 `["dlg-probe","dlg-quark"]` 清空结果盒，而 `#dlg-quark` 漏了没写进 HTML → `classList` 抛 `Uncaught`，`showModal()` 没执行，表现是"点齿轮没反应"。遇到这种"点了没反应"，先看 console 有没有 `Uncaught`，再对着 JS 里的 `getElementById` 一个个核对元素在不在。

- **一行里并排放两段文字，别指望空白字符**：HTML 源码里的换行会被折叠，渲染成「4.9 GB0%」。要么 flex/grid 的 `gap`，要么写死分隔符。`.detail-body .line` 当初就是只写了 `gap` 没写 `display:flex`。
- **HTML 模板串里别写反引号**：`mountDetail` 的骨架是 `panel.innerHTML = \`…\``，工具条的 `title` 想强调 `^虚天战纪` 就顺手包了一层反引号——模板串当场闭合，中间的 `^虚天战纪` 变成表达式（`^` 在那儿正好是异或，**语法居然合法**，`node --check` 一声不响），下一个反引号又开一模板，整串 HTML 从此错位。页面不报 JS 错，只写「读取任务失败：虚天战纪 is not defined」、任务列表空着，看着像接口挂了。要强调就写「」，或者干脆不加引号。守它的是 `tests/test_pick_filter.py::test_no_backtick_in_the_toolbar_markup`（切出那段 HTML 查反引号）和 `test_inline_script_parses`（让 node 解析一遍内联脚本）——静态断言看不出这种错位，只有真让解析器过一遍才发现。
- **`^` 要能配到「你看见的那个名字」**：筛文件框只把 `data-file`/`data-dir` 里的**整条路径**交给正则时，`^虚天战纪` 永远搜不到——那一行的路径开头是 `6凡ren修👈xian传/`，人看见的却是最后一段。现在 `applyPickFilter` 的 `hitRow(path)` 先试 `hits(path)`，再用 `pickSegs(path)`（按 `/` 拆开、丢掉空段）用 `.some()` 逐个试一遍——**整条路径、每一级文件夹名、文件名**三样都算；只试最后一段会漏掉中间那几级（`^第2季` 搜到目录了，可它下面文件的 `data-file` 里那段名字没人试），只试路径又会被上一级目录挡住。`$` 以前能对上是巧合（路径结尾就是名字结尾），`^` 才是暴露问题的那个。同理：任何"拿 `data-*` 里的值做匹配"的地方，先想清楚用户看到的是不是这个值。
- **筛文件时目录自己也算命中，且命中的目录要整棵摊开**：`applyPickFilter` 的 `walk(nodeEl, forced)` 里，目录拿自己的 `input[data-dir]` 路径去匹配（想搜「第 2 季」这种文件夹），命中就把 `forced` 往下传、子树里的文件全进 `pickShown`——搜到文件夹却看不见里面，等于没搜到；只有「自己没命中、下面也没文件命中」的目录才整棵收起来。树顶那行「全部文件」的 `data-dir` 是空串，不能拿去匹配（`/.*/` 会把整棵树都点亮），所以它单独排除。
- **`hidden` 只在没有别的 `display` 时管用**：`[hidden]` 的 `display: none` 是浏览器样式表给的，优先级最低——`.pick-row { display: flex }` 这类作者样式直接把它压回去，表现就是「设了 `hidden`，行照样看得见」。挑文件树的筛选（`applyPickFilter`）靠翻 `hidden` 实现（重搭几千行会丢勾选、也慢），所以 `app.css` 里专门补了一行 `.pick-row[hidden], .pick-node[hidden] { display: none; }`。给任何已经写了 `display` 的块加 `hidden` 开关，都要把对应的 `x[hidden] { display: none }` 补上；本来就在 `display: none/flex` 之间切的（`.pick-tools[hidden]`）已经写过，不用管。
- **`width: 100%` 不生效先看父级宽度**：详情头那个改名输入框（现在没了）曾经只有 205px，因为 100% 算在一个"跟着内容走"的包装 div 上（父级先按输入框默认 20 来个字符定宽，再让输入框填满它）。当时的修法是给左栏 `.panel-head.job-head > div:first-child { flex: 1 1 22rem; min-width: 0; }`——这条别删，现在靠它让长名字/长路径撑开。任何内联编辑都适用这条。
- **详情头不放可编辑的框**：`refresh()` 每轮都调 `renderDetail()`，任何放在详情里的输入框都会被下一轮冲掉（任务名原来就是点一下变输入框，为了活下来加过 `renaming`/`nameDraft` 两道保险；名字改成只读之后整套拆掉了）。真要再加内联编辑，照这三条来：`refresh` 在编辑期间跳过 `renderDetail`；`renderDetail` 只在换任务（或面板被整块重写过，判据是 `panel.contains(detailEls.files)` 为假）时 `mountDetail()` 搭骨架；编辑态用外部草稿变量，被重写也能恢复。
- **详情区别再整块 `innerHTML`**：几千行的任务下每次轮询重建三元组表格，会把滚动位置、按钮 hover 和正在输入的框一起扔掉（3000 行实测 87.7 ms，增量 2.2 ms）。现在是"骨架 + 指纹"：`rowSig(e)` 把会影响显示的字段拼成一个串（`id|name|rel_path|done|size|speed|conn|status|cloud_state|cloud_path|via|aria2|url_host|attempts|error`），行级相同就只调整顺序不换节点，格级用 `td.__sig` 跳过没变的格子；头部/进度/按钮各有自己的 sig（`descSig`/`statusSig`/`actionsSig`/`lineSig`/`barSig`）。两个坑：换任务时必须清 `rowCache`（否则会把上一个任务的行搬过来），行缓存只认 `e.id`，`rel_path` 变了要算进指纹。唯一还允许整块重写详情区的是轮询整轮失败时的 `showLoadError`——代价是那一刻的滚动位置会丢，下一次成功刷新会重新 `mountDetail`（判据 `!panel.contains(detailEls.files)` 就是为它留的）。
- **重组大块 UI 时只替换那一小块**：aria2 小灯重测时只替换灯本身，不重绘整块详情——否则滚动位置和悬停状态会一起被扔掉。
- **静态资源永远带版本戳**：`<script src="/static/common.js">` 没版本号、HTML 又没缓存头时，会出现"新 HTML + 旧 JS"的半新半旧组合——脚本在 `renderTasks` 里 `ReferenceError`，`#tasks` 停在初始的「还没有任务」，`poll` 又把异常吞掉，看起来就是任务全没了（数据其实都在）。现在 `server.py` 的 `page()` 把 `/static/x` 改写成 `/static/x?v=<mtime>`，HTML 带 `Cache-Control: no-store`；`poll(fn, ms, onError)` 有失败回调，`showLoadError` 把原因写在列表区，另有 `window.addEventListener("error")` 提示强刷。教训：本地工具站也别信浏览器缓存。
- **表单里字段的顺序要按「先给主对象，再给它的附属品」**：新建任务表单原来是「链接 → 提取码 + 任务名」，两个字段的顺序和填写逻辑拧着。现在是「任务名 → 链接 → 提取码」，提取码与「递归子目录」同排（`.row` 是 `align-items: flex-end`，所以复选框自然贴住输入框底边）。改顺序只动 HTML，JS 全按 `id` 取值，不受影响。打开表单时光标落在**任务名**（`setAddOpen`），并且 `select()` 选中已有内容：任务名必填、又是落盘目录名，先填它；链接是粘贴进来的，第二个填。名字框有旧值时整段被选中，直接输入就替换，不会拼在一起。
- **错误要能被看见**：任何"静默 catch 后不重绘"的轮询都会把异常变成"页面一片空白但没人知道"，至少把原因画到界面上。
- **详情里一行文件不是表格，是块**：照 AriaNg 排——第一行 `名字 | 进度条 | 状态 | 速度 | 按钮`，第二行 `数字`（靠左，占名字那列）加 `标签`（铺右边四列），靠 `.frow` 的 `grid-template-areas` 摆位（DOM 顺序是 7 个 `div`，`rowCells(e)` 返回的 7 块和 CSS 里的 areas 一一对得上，`tests/test_detail_render.py::test_row_is_seven_blocks_in_aria2_order` 两头都钉住）。**进度条只占中间一列（实测 1360 宽时约 300px ≈ 一行三分之一），不横跨整行**；条是**长方形**（`border-radius: 0`）、固定 .62rem 高，百分比不压在条里，而是条右边固定 2.6rem 的一格（`.frow-pct`，颜色走 `--text`）——压在条里时白字在浅色轨上、黑字在深色填充上都读不清，两套主题没法同时保证对比度。填充是 `--accent-dim → --accent` 的蓝色渐变（逐文件按状态换成 `--success` / `--warn` / `--danger`）。
- **任务级进度条的颜色只在 `barTone(job, s)` 一处判定**：整个任务下完了绿（`.bar.ok`，`--success-bar → --success`）、有失败红、暂停黄、其余主色蓝。以前卡片和详情头各写了一份，都只想到了红黄两档，下完了还是蓝的——看着像还在下；现在两边都调 `barTone`，`tests/test_detail_render.py::test_a_finished_job_bar_turns_green` 会拦。要加信息，加的是"标签"（`entryChips`）或"数字"（`entryNums`），别再把它变回一列；再往下加第三行就先想想能不能挤进这两行——13 列的宽表在窄屏要横向滚，每秒在变的速度和一堆静态列挤在一起。
- **百分比不许四舍五入成 100%**：`Math.round(done / total * 100)` 再把 99.6% 封顶成 100%，页面上就会出现「100% · 下载中」，跟 aria2 那边的 99.94% 对不上，人以为卡死了。现在分两件：`fmtPct(done, total)` 专门**写给人看**——字节没齐绝不写 100%（**两位小数**，最多 99.99%，跟 AriaNg 的 99.94% 对得上；没动的写「0%」，下齐了才写「100%」），`pctOf(done, total)` 专门**画条**——不四舍五入，99.69% 的条不该看着已经满了。逐文件那行的「已下 / 大小」在下载中给两位小数（`fmtBytes(bytes, digits)`），否则 99.69% 会配着「7.5 GB / 7.5 GB」一起印出来。
- **新类名先查有没有人用**：`.fname`（drives.html 的图标+文件名）和 `.chip`（logs.html 的筛选按钮）都是现成的类，直接复用会把这几个页面带歪。逐文件那套一律 `frow-` 前缀 + `fchip`，别图省事用通用名字。

## 界面配色（跟随系统 / 浅色 / 深色）

- **颜色只写在 `src/web/app.css` 顶部那几组变量里**，规则里一律 `var(--x)`：`:root` 是暗色（OpenList 的 Hope UI 那套，也是默认），亮色的同一批取值写了两遍——`:root[data-theme="light"]`（手动选了浅色）与 `@media (prefers-color-scheme: light) { :root:not([data-theme="dark"]) }`（跟随系统且系统是浅色）。**CSS 没有混入机制，这两份必须手工保持一致**，`tests/test_theme_css.py` 会逐条比对，改一边忘了另一边测试就红。查漏：`grep -nE '#[0-9a-fA-F]{3,8}\b|\brgba?\(' src/web/app.css | awk -F: '$1>190' | grep -v 'rgb(var('` 应该没有输出（83 是 `:root` 变量区结束的行号；被 `grep -v` 放过的那批是 `rgb(var(--accent-rgb) / .12)` 这种变量拼出来的颜色，属于合法写法）——规则里只要冒出一处字面量，那个角落在另一套主题下就会留在原色上（暗色里的深色块在白底上格外扎眼）。
- **亮色不是把暗色反转**：主色/状态色在白底上要压暗一档才够对比，所以亮色块里 `--accent`/`--success`/`--warn`/`--danger`/`--info` 都是重算的深色。主色是蓝：暗色 `--accent: #3b82f6`（在深底上 4.88:1，做文字/描边/图标够用），但它压白字只有 3.68:1，所以实心按钮另用 `--accent-fill: #2f6fe4`（4.65:1）；亮色 `--accent` 与 `--accent-fill` 同为 `#2563eb`（白字 5.17:1）。改主色时这两个对比度都得重新量，别只换 `--accent`。带透明度的底色（灯晕、选中行、pill 底）用 RGB 三元组写 `rgb(var(--accent-rgb) / .12)`，同一处 alpha 在两套主题下都成立；想加新色先加变量，别在规则里写死。
- **两套都要定义满，但不必都重复**：亮色块覆盖 43 个变量，`--on-accent`（白字）、`--radius`、`--topbar-h` 从暗色那组继承；反过来，任何只在亮色块里定义、暗色块没有的变量都是 bug（暗色下会取到空值）。
- **"跟随系统"这条路不许写 `data-theme`**：`src/web/theme.js` 在 `<head>` 里同步跑，只在手动选了浅色/深色时给 `<html>` 写 `data-theme`，跟随系统时 `delete` 掉这个属性、交给 CSS 媒体查询——这样 JS 被拦或出错，配色依然跟着系统走。它必须放 head：body 末尾的脚本要等 DOM 解析完，手动选了浅色的人会先看到一帧深色（登录页没有顶栏、也不加载 `common.js`，配色照样得跟上）。
- **顶栏那个三态开关是 DOM 造出来的一块，不是 `#tb-health` 里面**：`#tb-health`（灯 + 测试时刻）每次重测都整块重绘 `innerHTML`，开关放进去会被下次重测擦掉；它是 `common.js` 的 `ensureThemeSwitch()` 追加的 `#tb-theme`，靠"追加在 `#tb-health` 之后"排到最右。选中态由 `pandl:theme` 事件回填，点按钮只调 `window.pandlTheme.set(mode)`（写 `localStorage` 的 `pandl.theme` + 重跑 `apply()`），不要在点击处再画一遍。
- **换页不重测、刷新才测**：顶栏那颗 OpenList 灯以前每个页面加载都真去敲一次 `/api/health/openlist`，点导航换页也照样敲——换个页不是要新状态。现在的口径：结果进 `sessionStorage`（`pandl.openlist.health`，10 分钟有效），点顶栏链接时先记一笔 `pandl.nav.click`，落地那页看到这笔就照着上次画、不发起请求；**刷新（F5）/直接打开没有这笔标志，就真测一次**。点灯本身永远是强制重测。整页跳转传不了参数，能用的只有 `sessionStorage`；`performance.navigation.type` 分不出点链接和敲地址，别指望它。
- **顶栏那一格要写进 HTML，不能靠脚本创建**：`#tb-health` 原来由 `common.js` 用 `appendChild` 造，首帧没有、脚本跑完才出现，换页时看着就是闪一下。现在四个页面的顶栏里都先写好 `<div id="tb-health" class="tb-health"></div>`（放在 `</nav>` 之后、配色开关之前），脚本只负责填内容——顺序不能挪，`margin-left:auto` 靠这个顺序把右端那一簇顶到最右。
- **顶栏的取舍顺序**：`#tb-health` 的 `margin-left:auto` 把右端这一簇顶到最右，所以每加一个控件都要重新算宽度。现在是 920px 以下舍测试时刻、760px 以下舍配色开关、560px 以下舍对象名——**顶栏在窄屏上本来就恰好 0 余量**，加任何东西都会溢出，别只按桌面宽度验证（`.agent/theme_switch.py` 里有 10 个宽度的横向溢出断言）。放大顶栏字号后紧的那一档从 920 挪到了 **921**：导航 1.2rem + 横内边距 `.7rem` 刚好塞下，`.7rem` 是拿来救这 6px 的，再放宽就溢。
- **顶栏只有 `--topbar-h` 一个高度变量**：它同时管 `.topbar`、`.ol-topbar`、`.page-drives .ol-topbar`，以及 `.main` 的 `flex` 高度（`.main` 自己撑满顶栏以下的剩余空间，不再写 `min-height: calc(100vh - var(--topbar-h))`）。以前 `.ol-topbar` 里写死 `3.75rem`、两处 `calc()` 又各抄一遍 `3.75rem`，改一处就会和 sticky 顶栏错位——现在一律走变量。
- **图标/字号和上下留白别靠眼睛调**：`.agent/measure_topbar.py` 在每个宽度上量 logo、品牌字、导航格、右端一簇到顶栏上下边的余量（`--mobile` 复现 `theme_switch.py` 的 mobile 模拟，`--shot` 存图）；`.agent/topbar_ink.py` 从截图里量**墨迹**的上下留白（图标 64 格里上下各留 7.5/6 格，盒子居中不等于墨迹居中，所以盒子余量要比想要的大一档）。当前：bar 52px、logo 盒 40px（墨迹 31.2，离上下边各约 10）、品牌字 1.25rem、导航 1.2rem。
- **`color-scheme` 和 `theme-color` 是两件不同的事**：`:root` 的 `color-scheme: dark` 与亮色块里的 `light` 决定原生滚动条/下拉框/复选框的配色，必须在 CSS 里；`<meta name="theme-color">` 只管手机浏览器地址栏，5 个页面各写两条带 `media="(prefers-color-scheme: …)"` 的，另加 `<meta name="color-scheme" content="dark light">` 让首帧就按"两者皆可"渲染（否则加载瞬间会先闪一下白底）。手动选了主题后由 `theme.js` 把这两条 meta 的 `media` 去掉、`content` 改成当前底色（不然系统暗、页面亮时地址栏还是黑的），回到"跟随系统"再把 `media` 还回去。
- **暗色实心按钮的对比度由 `--accent-fill` 兜底**：白字压 `--accent #3b82f6` 只有 3.68:1，过不了小字的 4.5；按钮底色因此走 `--accent-fill: #2f6fe4`（4.65:1），`--accent` 只做文字/描边/图标（深底 4.88:1）。换主色时这两个值要一起量。
- **怎么验**：`.agent/theme_shots.py`（两套主题逐页截图 + 媒体查询/底色/对比度断言）、`.agent/theme_audit.py`（逐元素算实际背景与文字对比度，报暗色块/亮色块/对比度不足）、`.agent/theme_states.py`（聚焦描边、占位符、悬停、弹窗遮罩这些静态截图看不出的状态）、`.agent/theme_switch.py`（三态开关：系统外观 × 选择的矩阵、点选/刷新/回到跟随系统、顶栏 10 个宽度的取舍与溢出）、`.agent/theme_switch_pixels.py`（截图里核对选中格真的是主色实心、图标真画出来了——**要用 DSH 自带的 python 跑**，`.venv` 里没有 Pillow）。切换主题靠 `Emulation.setEmulatedMedia({features:[{name:"prefers-color-scheme",value:"light"}]})`，不用改系统设置；`Runtime.evaluate` 里算对比度时注意 `getComputedStyle` 拿到的 `rgba(0, 0, 0, 0)` 要向上回溯到真正有底色的祖先。
- **同一类东西只留一个变量**：chip 悬停描边并进 `--line-strong`、错误提示文字并进 `--danger-text`、搜索框底并进 `--sunken`、顶栏底色 alpha 固定 `.92`——原来两处各写一个近似值，改一处另一处就不跟。换配色只改变量区，规则里不写字面量。

## 图标（favicon / 顶栏 logo）

- **一套图形，四份文件**：`src/web/favicon.svg`（64 格）→ `icon-32.png`、`apple-touch-icon.png`（180，满幅方图 `rx=0`，圆角交给 iOS 自己切）、`favicon.ico`（16/32/48 三张 PNG 塞进 ICO 容器）。`/favicon.ico` 不走 `/static`，是 `pages.py` 里的 `FileResponse`。
- **改形状要重跑 `.agent/icon/build.py`**，形状只在那脚本里定义一次，出 PNG 靠 `rsvg-convert`，ICO 是手写的 PNG-in-ICO（6 字节头 + 每张 16 字节目录项 + 原始 PNG 字节）。别手改成品 PNG，改完对不上。
- **16px 才是硬约束**：64 格里 1px = 4 个 viewBox 单位，关键边要落在 4 的倍数上，否则箭头头部会整行丢掉；两块图形之间的缝小于 8 单位（=2px）会被抗锯齿糊成一条浅灰带，看着像脏点而不是留白——所以云和箭头之间留 8 单位。
- **云只能这么画**：平底圆角矩形当身子 + 中央凸起 + 左右两个肩部圆。三个差不多高的圆直接取并集会被抹平成椭圆/蘑菇，读不出云。
- **顶栏那枚是内联 svg，五个页面各一份**（`index` / `drives` / `login` / `logs` / `settings.html` 的 `.ol-logo`），`fill="currentColor"` 跟着 `.ol-logo { color: var(--accent) }` 走。它和 favicon 同源同形——**改形状得五处一起改**，漏一个页面就会出现两个 logo。
- **判断小尺寸糊不糊，别看截图，转 ASCII**：`rsvg-convert` 渲染成 PNG → `sips -s format bmp` → 逐像素按亮度映射成字符（`.agent/icon/gen.py` 的 `art()`）。16px 的成败在这一层看得最清楚。顺带一提 `.venv` 里没有 Pillow，这条链路只靠 rsvg + sips + struct。

## 状态与按钮

- **一个任务只显示一个状态**：后端 `job.status` 与前端 `job.paused` 各画一个 pill 会出现「待调度 已暂停」这种自相矛盾的组合。统一走 `common.js` 的 `jobState(job)`：`paused` 且非终态 → `paused`，否则 `job.status`。优先级 **已完成（老数据里的「已取消」同理）> 已暂停 > 有失败 > 进行中/待调度**——"为什么一点没动"比"有失败条目"更该先说；失败信息没丢（进度条变红 + 按钮写「重试失败 (N)」）。
- **状态和按钮分两组**：左 `.job-status` 只读 pill，右 `.job-actions` 按钮，中间 1px 竖线。暂停/继续是同一件事的两个方向，合成**一个按钮**（`data-act` 在 `pause`/`resume` 之间切换），不会同时出现两个、也不会两个同时灰。按钮点击时别无条件 `button.disabled = false`，否则会把"按状态置灰"的按钮复活——记下 `wasDisabled` 再还原。
- **灯上的文字必须写回名字**：健康检查把文案设成占位的「…」却忘了写回，页面上就只剩两个没有名字的绿点。灯的 level class 也要映射对：JS 给的是 `green/yellow/red`，CSS 认的是 `.dot.g/.y/.r`，映射错过一次，红黄绿其实从没生效过。
- **全局动作不进任务页工具栏**：任务页被 `GET /api/overview` 每 3 秒刷一次（切回前台立刻补一次），所以「刷新」这种"把下一次轮询提前 0～3 秒"的按钮是纯冗余，删掉；要手动重试只在出错横幅里给。
- **「推进一次」是排障阀，放在设置页**：它会真去 `poll()` + `schedule()`（问 aria2、提交待下载），跟后台每 `poll_interval` 秒自动跑的是同一个 `tick()`，所以放在设置页「任务池」下面，写清"调试用、等价于 `curl -X POST /api/tick`"。留着是因为改完设置想立刻生效、轮询间隔调大了不想等、排查"这个文件为什么还没提交"；它不是日常按钮，不该跟筛选/搜索并排。

## 连通状态要说「什么时候测的」

- **只给绿黄红，等于没给状态**：一个绿点可能是十秒前测的，也可能是昨天的。所以每个「测一下」的结果都带测试时间：后端给完整的 `YYYY-MM-DD HH:MM:SS`（`health_routes._stamp()`），界面只显示钟点——`healthClock()` 把日期掐掉，渲染成 `测试时间：15:06:12`，完整时刻放在 `title` 里。日期对判断灯新不新没用，反而把顶栏撑宽。
- **时刻由后端生成**：`%Y-%m-%d %H:%M:%S`，跟服务器时间一致、能直接对着 `server.log` 查；不要用浏览器时间（用户机器的时区和时钟都不可信）。前端 `paintHealth` 里留了一个兜底：结果里没有 `checked_at`（比如纯前端判断的"还没填访问码"）才退回本地 `healthStamp()`。
- **"测试中…"要把上一次的时刻擦掉**：否则点下去那一刻还挂着十分钟前的时刻，看起来像"已经测完了"。统一走 `common.js` 的 `healthTesting(root)`——灯先黄、文案「测试中…」、时刻清空。
- **失败也要有时刻**：红/黄一样带，那是排查"这次到底什么时候连不上"的唯一线索。
- **静态文件不设 `Cache-Control`，就会出现"两个页面长得不一样"**：默认的 `StaticFiles` 只给 `Last-Modified` / `ETag`，浏览器按 Last-Modified 自己猜一个新鲜期；改完 `app.css` / `common.js` 之后，这一页刷新拿到新的、那一页还拿着旧的（顶栏时刻那块宽度对不上就是这么来的）。所以 `app.py` 用 `_NoCacheStatic` 分发 `/static`，一律 `Cache-Control: no-cache, must-revalidate`（带 ETag，没改就是 304，代价很小）。**改前端样式后如果还看到旧样子，先怀疑浏览器缓存，让用户刷新一次**。
- **钟点要换一套字体，否则顶栏宽度会跟着时刻变**：正文字体 PingFang 的数字是比例宽度，`font-variant-numeric: tabular-nums` 对它不生效——`11:11:11` 只有 2.93em，`88:88:88` 要 4.13em，18px 字号下差 22px。所以钟点不直接写在 `.tb-at` / `.stamp` 里，而是 `<span class="clock">` 包一层。`.clock` 两道保险：①系统 sans（macOS 上是 SF Pro，支持 tnum 特性）+ `tabular-nums` + `font-feature-settings: "tnum" 1`，数字等宽（`11:11:11` 与 `88:88:88` 都是 3.892em）；②`display: inline-block; width: 4.2em` 把这一格的宽度直接钉死——这样即使某个浏览器/字体不支持 tnum（字宽又变回比例），宽度也不会跟着时刻动。4.2em 是按最宽的 `88:88:88`（PingFang 下 4.13em）留的余量。别改成 `ui-monospace`——等宽字体每个数字 0.6em，比 SF 的 0.49em 宽一圈，时刻会把顶栏顶长 20px。实测：换时刻、换页、F5、以及强制把 `.clock` 换回 PingFang（模拟 tnum 失效）四种情况下 `#tb-health` 都稳定在 371.31px。
- **正文宽度写死在两处，改一处就会"有的页占满、有的页不占满"**：网盘页 `.drives-wrap` 和设置/记录页 `.settings-wrap, .logs-wrap` 各写一条 `max-width`（现在是 1320px，`.tasks-wrap` 自己按 2200px 走两栏）。三页要看起来一样宽，两条就得同步改；`tests/test_theme_css.py::test_three_content_pages_share_one_content_width` 把这两个数钉住。实测 1400 宽下三页 wrap 都是 32.5→1352.5；1600/1400/1200/1000/940/700 六档宽度下三页坐标相同、无横向溢出。
- **滚动条属于顶栏下面那一块，不属于整页**：内容长的页面（任务/设置/记录）有竖向滚动条，整页滚动时那条 15px 的槽会紧贴窗口右边、连顶栏一起挤窄；网盘页内容短没有滚动条，于是四页的顶栏和"灯 + 时刻"看着不等长（宽度其实都是 371.31，差的是内容区被滚窄 15px）。现在外壳是整屏高的 flex 列：`.app { display: flex; flex-direction: column; height: 100vh }`（`@supports` 里补 `100dvh` 给手机地址栏），`.topbar { flex: 0 0 auto }` 横贯整个窗口不参与滚动，滚的是 `.main { flex: 1 1 auto; min-height: 0; overflow-y: auto; scrollbar-gutter: stable }`——滚动条从顶栏下沿才开始，且用 `scrollbar-gutter` 在块内预留槽位，有没有滚动条里面的内容都同宽。实测 1400 宽：四页 `#tb-health` 右端都是 1252.58、配色开关右端都是 1372、页面自身不滚（`pageScrolls=false`）、`.main` 从 y=52 开始；1600/1400/1200/1100/1000/940/700 七档宽度下四页坐标逐档相同。顺带记住：`.main` 变成滚动容器后，里面的 `position: sticky` 贴的是`.main` 的顶（`top: .75rem`），不再是视口顶（原来是 `4.55rem` 让开顶栏）。**排查"两页长得不一样"的先后顺序：滚动条 → 浏览器缓存 → 页面自己写了不同的 CSS。**
- **浏览器回归别在请求飞行时密集打点**：`Runtime.evaluate` 每 0.35 秒轮询一次会让页面侧的网络请求迟迟不下沉，看起来像"卡在测试中"。点完先 `sleep 2s` 再轮询。

## 详情头的职责划分

- `.panel-desc` 只说一件事：**从哪下、aria2 通不通**（`/薛成韵-阿里云盘/…mkv → aria2 正常`）。文件数和容量在下方的进度行里（`18.6 MB / 4.9 GB`）。详情头这一行**不写套件名**：只有连通灯的 `title` 里带（排障要用），本地落盘目录也放在 `title` 里悬停可见。左侧任务卡另有一行 `aria2 飞牛 → /vol2 › … › aria2/pan_download`——那是**按任务**的「交给哪套、落哪个目录」，用户要的就是"不点开也知道文件下到哪"；别因为详情头收着写，就把卡片上这行也删掉，两者说的不是一件事。
- **来源永远写全，不做基于名字的省略**：曾经"标题和路径最后一级相同就去掉那一级"，结果盘根的单文件任务和整盘任务长得一模一样（都只剩 `/薛成韵-阿里云盘`），看不出选的是哪个文件。名字和来源是两件事，重复文件名是可以接受的代价。路径长就折行（`.panel-desc { overflow-wrap: anywhere }`）。
- **进度三段的顺序固定**，左侧任务卡与详情共用 `index.html` 的 `progressParts(job, s)`：`0/5 个文件` · `0 B / 22.3 GB` · `0%`（完成数/总数 → 已下/总量 → 百分比）；0 字节写 `0 B` 而不是 `0.0 GB`。
- **逐文件那块先给"到手多少"**：`已下 / 大小` 在前，然后是剩余时间和连接数（连接数对夸克限速是硬指标）。下载链接提供方、套件名、主机这些排障信息不上界面，别再加回标签里。

## 访问码

- **中间件是全局的，登录页自己也得能打开**：白名单必须含 `/login`、`/favicon.ico`、`/static/*`，以及 `/api/auth/{state,login,logout}`。顶栏那盏 OpenList 灯就是典型——它调 `/api/health/openlist`，未登录必然 401，所以登录页干脆不画顶栏。
- **页面回 302，接口回 401 JSON，不能统一 302**：`fetch` 跟着跳转拿到的是登录页 HTML，`res.json()` 抛 `Unexpected token '<'`，页面上只看到一句莫名其妙的错。接口回 401 且带 `auth_required`，`common.js` 的 `api()` 收到 401 自己 `location.replace("/login?next=…")`，各页不用各写一套。
- **换口令必须换签名密钥**：不然旧 cookie 在有效期内照样能进——"改了码但别人还在里面"。反过来，保存的那台浏览器要在**同一个响应里**补发新 cookie（`issue_cookie`），否则一顿操作把自己踢回登录页。
- **口令那一格永远渲染成空**：接口只回 `enabled` / `session_days`，不回哈希也不回口令；空字符串的语义是"不改"。要关掉得显式给 `clear: true`，否则"清空输入框再保存"会被当成不修改。
- **cookie 用 `httponly` + `samesite=lax`**：这站没有跨站调用，`lax` 够用，`httponly` 让页面脚本拿不到票。别图省事把票放 `localStorage`。
- **限速只放内存**：重启清零是有意的（这不是堡垒机）。要落库先想清楚按什么算人，以及 NAT 后面一群人共用出口 IP 的情况。

## 弹窗字段只对某类盘有意义就隐藏

「登录凭据（Cookie）」一行只有夸克用得上。之前所有盘都摆着这一行和「浏览器 F12 → Network → Cookie 整条复制」的提示，阿里云盘的用户看到只会以为"我这个盘也要填 Cookie"。现在 `src/web/drives.html` 给这一对 `dt/dd` 打 `data-quark-only`，`openDriveDialog` 按 `row.direct_supported` 切 `hidden`（配套 CSS `.dlg-kv [hidden] { display: none !important; }`）。规则：一个字段如果只对某类盘/某个模式有效，就当它是那一类盘的字段——不适用时整行消失，而不是留着变灰或留着让人猜。

## 占位文字要按输入框的实际宽度挑

数字输入那格原来 `width: 6rem`（内宽 76px）配 `空 = 读 OpenList 的真实值`（实测 159px 的占位文字），用户只看到半句话。现在输入统一 `9rem`（内宽 124px），占位缩成 `空 = 读真实值`（82px），完整说明放进下方 `.hint`。规则：placeholder 只写"空着会怎样"这一句，单位和取舍条件挪到 hint；写之前量一下 `clientWidth` 和 `measureText`，别看设计稿。

## 用户界面不解释实现

「直连」那行曾经写着「…；从哪个目录开始找文件按这个盘的挂载路径自动识别」。它解释的是 `QuarkClient.resolve()` 的内部行为——自动识别是本该发生的默认事，写出来反而暗示"这里可能需要你干预"。已经删掉，只留「勾上后由本项目直接向夸克取一次性直链并交给 aria2（要填 Cookie）」，即用户需要知道的那半句。规则：提示里不出现"我们是怎样实现的"，只写"你要做什么"和"会发生什么"。

顺带的措辞约定：**不要把"支持谁"写在别人的面板里**。「直连目前只支持夸克网盘」对阿里云盘的用户来说是在说别家的事，现在统一成「此网盘不支持直连」——只说这个盘会怎样。同一句话在 `src/web/drives.html`（弹窗提示）、`src/server/pandl/infra/settings.py`（保存校验）、`src/server/pandl/web/drives_routes.py`（健康检查）三处保持一致，改文案要三处一起改。

## 工程习惯

- **测试必须用自己的临时库**：`infra/config.py` 的 `db_path` 默认落在 `state/pool.db`，`tests/test_settings.py` 的 `cfg` fixture 因此把测试任务写进了正在用的池子（一次 `pytest` 就往真库里塞了几条）。凡是用 `build_config` 建 app 的用例，先把 `pool.db_path` 指到 `tmp_path`。
- **墓碑逻辑：`name not in patch`，不是 `patch.get(name) is not None`**：缺失键取出来就是 `None`，于是"删套件/删网盘"从来没真正生效过。凡"以整张表为准、缺的写墓碑"的地方都按这个写法抄，并配回归用例。
- **诊断脚本的依赖不进运行依赖**：`.agent/` 下的脚本靠 `websockets` 连 Chrome DevTools，故意不写进 `pyproject.toml`，换机器跑要先 `uv pip install websockets`（用 `.venv/bin/python` 跑，系统 python 没有这个包）。
- **没有浏览器插件时怎么验 UI**：视觉后端限流、`browser-skill` 没装的情况下，用 Chrome `--headless=new --remote-debugging-port=<port>` + CDP 跑 JS（`Page.navigate` → `Runtime.evaluate` 断言 DOM/计算样式 → `Page.captureScreenshot` 存 `.agent/shots`）。注意 `Runtime.evaluate` 的表达式要把 `return` 包进 `(() => { … })()`，多行字符串在探针里别用 `"\n"`（会变成真换行报 `SyntaxError`），`/json/new` 只接受 **PUT**。

## 夸克分享：链接里的目录那一层就是树根

- 夸克网页点进分享里的某个文件夹再复制链接，fid 藏在 fragment 里：`#/list/share/<32 位 fid>`。分享链接本身（`/s/<share_id>`）不带这一层。
- 认到 fid 就**从它往下列**：`rel_path` 从它下面算起，转存落 `<挂载>/<转存目录>/任务名/文件`。不这么做会多套一层目录名（`任务名/B ハ佡/4K HDR.mkv`），用户看到的树也多一层没用的根。
- **任务必须记住这个 fid**（`jobs.share_root_fid`）：每次转存前都要重走一遍分享（票据几分钟就过期），重走时从根（`0`）开始的话 `rel_path` 对不上，就会报「分享里找不到这个文件了」。老任务这一列是空的，走 `0`，行为不变。
- fid 也可能指一个文件：当目录列是空的，这时退回整条分享、只留那一个，`rel_path` 照实带路径——这样转存和"从根走"是同一套目录。

## 夸克直链

- **直链是"要一次给一次"的**：`POST /1/clouddrive/file/download` body `{"fids":[fid]}`，返回的 `download_url` 有时效；`file/sort` 只能逐级列（按 `pdir_fid`），所以 `QuarkClient.find_fid()` 是一段一段比 `file_name`（记得 `html.unescape`，夸克会把名字转义）。
- **直链校验三件头**：`Cookie`、`Referer: https://pan.quark.cn/`、桌面版 `User-Agent`。少 Referer 会被拒；这三件由 `quark.download_headers()` 交给 aria2 的 `header` 选项。
- **Cookie 要用"取链那一次"的那份，否则 412**：`POST /file/download` 的响应会带 `Set-Cookie: __puus=<新值>`，返回的直链 `auth_key` 是按**新值**签的。拿配置里存的旧 Cookie 去下，Tengine 回 **412 Precondition Failed**（不是 403、也不是"Cookie 失效"，三件头怎么换都没用）。
  - 2026-11 的真实故障：转存成功、链接取到，aria2 连续 3 次 `errorCode 22 … status=412`。同一个 URL 换 `__puus` 为响应里那份立刻 206。
  - 修法在 `QuarkClient._absorb_cookies()`：每个响应都把 `Set-Cookie` 并进 `self.cookie`（`_pairs` 逐键替换，其它键不动），`_request` 里请求前置地做，所以下一次请求与 `download_headers()` 拿到的都是新值。`QuarkAccount.cookie` 是 `api.cookie` 的属性代理，`download()` 里 `await download_url()` 先跑、`self.cookie` 后读，顺序天然正确。
  - 别把刷新后的 Cookie 写回 `settings.json`：那是账号运行态，写进用户配置会在 Cookie 轮换时变成"配置文件里的假凭据"。每次取链由服务端重新下发，够用。
  - 排查同类问题的顺序：先拿直链在 shell 里 `curl -r 0-1023` 配三件头 → 412 就别再折腾头，去比 `Set-Cookie` 里的 `__puus` 与手里的那份；206 才是头的问题。
- **`23018` 不是"重试就好"**：它表示单文件超过账号允许的直链大小（50GB 上下），换 base 也没用——`QuarkSizeLimit` 直接把话说明白（改成「OpenList」），别让它进重试队列空转。
- **夸克按连接限速，一条连接只给 ~40 kB/s**，总速度基本等于「连接数 × 单连接额度」。同一 8GB 文件、同一台 aria2 实测（2026-11，每格 2 分钟稳态）：直链 4 连接 162 kB/s、16 连接 640、32 连接 275~554、64 连接 543、127 连接 1330 kB/s。偶尔还有一段十几秒的爆发窗口（127 连接时见过 ~17 MB/s、300MB 左右），那是额度短时放宽，不能当稳态看。对照 OpenList `/d/` 代理：63 连接 560~660 kB/s、单连接约 8.9 kB/s。**所以"直链慢"是假象——直链的单连接额度比代理高 4~6 倍，慢的一直是连接数。**
- **提交 aria2 只传 `dir`/`out`/`header`/`continue`，并发参数一个都不传——和 OpenList 完全对齐**：OpenList 服务端 `AddURL()` 只给 `{"dir": …}`，网页端只给 `{out, dir, check-certificate}`，`split` / `max-connection-per-server` / `min-split-size` / `max-concurrent-downloads` 全仓库没有一处设置。本项目照这个来：曾经有过一条「每条盘 `connections` 配置」（默认 0 不传，天翼填 8 压并发躲 403），2026-12 已按「严格对齐、方便查问题」的要求整条删掉。**要调并发就改远端 `aria2.conf`**（灰机是 `split=64`/`max-connection-per-server=32`，飞牛 128/128/4M），那是那台机器的事。这里曾经写死 `split=4`，把宿主的 128 条压回 4 条，8GB 文件从此卡在 160 kB/s 下不来——这正是"本项目别碰并发参数"的由来。天翼若再踩 403，正确方向是改走 OpenList 的可重试入口（见上一条 `/d/` 的实测）或调远端 conf，不是让本项目压连接数。
- **别拿 `getOption` 判断"调用方传了什么"**：它返回的是生效值，全局值会回填进来。加一条什么都不传的任务，`getOption` 照样回 `split=128`，和 OpenList 那条一样。
- **连接数要问 `connections`**：`tell_status(gid, KEYS)` 的 `KEYS` 里带上它，落到 `entries.conn`，页面上就是那行「N 连接」。只在 `status=active` 时记，停着/下完写 0——留个 109 在那儿会让人以为还在跑。夸克按连接限速，这个数是判断「慢在连接少还是线路差」的第一手证据。
- **删除任务 = 对每个没完成的文件点一次删除**：两个入口共用 `Worker._pause_entry(entry)`，它先看状态再决定要不要说话——`linking`/`queued`/`downloading` 才按暂停，`paused` 直接算（早就在 aria2 里停着），**`verified`/`cleaned`/`failed`/`cancelled`/`removed`/`deleted` 一律 `idle`，一个 RPC 都不发**。别在别处再写一遍「遍历条目按暂停」：两份实现一定会漂——之前逐文件 ✕ 就没看状态，删一行下完的文件也会朝 aria2 打一次 `forcePause`（然后吃一个「找不到任务」的错）。
- **对 aria2 只写三件事：提交、暂停、继续**：`Aria2Client` 上只有 `add_uri` / `pause` / `unpause` 会写，其余方法全是读（`tell_status` / `tell_active` / `tell_waiting` / `tell_stopped` / `global_stat`）。`forceRemove`、`removeDownloadResult`、`changeUri`、`changeOption` 这些写口已经从客户端里删掉，代码里再想「顺手清一下」也没函数可调——要保证「删任务、删行都只按暂停」，最快的办法是让别的写法不存在。
- **删任务只按暂停，不摘 aria2 里的任务**：`purge_job` 只调 `forcePause`（不再 `forceRemove` + `removeDownloadResult`）。`forceRemove` 会连记录一起抹掉，删完 AriaNg 里一点儿痕迹都没有，用户没法事后确认"这条到底下到哪儿了"。留着那条暂停任务还有个副产品：它和 `.aria2` 控制文件一起把进度钉在盘上，重新转存后新建任务能接着已下的字节。代价要说清楚——旧直链绑的是旧 fid，云端副本一删就失效，点「继续」只会 403，所以「留痕」不等于「能续」。
- **任务活过来就清掉旧报错**：`_sync_from_task` 走 `active`/`waiting` 分支时，如果 `entry.error` 非空就清掉。不清的话，重新提交/换过 gid 之后那行会一直挂着红字，看着像"边下边错"。
- **`changeOption` 改 `split` 对已在跑的任务无效，但"移除 + 用新参数重加"会重切**：aria2 只在建任务时切分片，改完 `getOption` 显示生效、连接数却不动。要提速就先 `aria2.remove` 掉那条，再用同一 `dir`/`out` + `continue=true` 重新 `addUri`（同一条 URL 也行）——它认领盘上的 `.aria2` 控制文件，进度一分不丢，分片按新参数重切。实测 8GB 那条：移除前 4 连接 304.6MB/156 kB/s，重加后同一位置续传、109 条连接、862 kB/s。
- **Cookie 不回显**：`settings.view()` 给的是 `mask()` 过的串，页面原样提交回来时 `is_mask()` 判定为"没改"，`_drives_patch` 就不写这个键；否则每次保存都会把 Cookie 覆盖成 `****abcd`。
- **直连的起点不用人填**：OpenList 的挂载名是本地起的，夸克只认 fid，所以 `QuarkClient.resolve()` 按顺序试「配置里的 root_fid（手工覆盖）→ 账号根目录 → 挂载路径的尾巴逐段缩短」三个档，第一个真能找到该文件的胜出，结果按挂载路径缓存（`_bases`）。挂的是账号子目录（如 `/夸克盘/剧集`）时自动落到「剧集」这一级；界面上不再让人填 fid。`base_for()` 是「测试直连」用的同款猜测（没有具体文件可探，只能按路径找目录）。
- **勾了直连却没 Cookie**：`AppState.rebuild` 只给"有 cookie 的直连夸克盘"建客户端，取链时拿不到客户端就报「勾了直连，但没有可用的 Cookie」，而不是抛 KeyError。

## 删除云端（P0 下载完删源）

- **只删"这一次下载完的那一个文件"**：路径用 `挂载点 + rel_path` 重算，拆成 `dir` + `names` 交给 `/api/fs/remove`，不递归、不顺带删空目录。删目录是另一种操作，别混进来。
- **删失败不能把任务标失败**：文件已经下好了，删不掉只是"云端没清干净"。写 `entries.cloud_state=failed` + 一条 warn，任务照旧 completed，页面给「补删云端」按钮重试。
- **删之前只认 aria2 的状态**：`status=complete` 且 `completedLength == totalLength == entry.size` 才算下完；本机看不到远端 aria2 落的文件，本项目也不做本地校验——下载有问题就让问题暴露在直链 / OpenList / aria2 上（见 `docs/todo.md` 的「留着不做」）。
- **勾选框默认不勾**：删的是用户自己的数据，默认保留；勾了先 `confirm` 一次，文案写明"只删文件、不删目录、多数网盘进回收站"。
- `cloud_state` 跟下载状态是两条线：`status` 说"下到哪一步"，`cloud_state` 说"网盘上那份还在不在"，页面分两列显示。
- **删完文件要清空目录**：`_prune_up()` 从文件所在目录自底向上删空目录，每删一级都现列一次目录确认真空了（OpenList 列出来的结果只能证明"此刻云端没有文件"，证明不了里面没别人放的东西）；上界是 `cloud_root()`＝挂载点+任务起点（分享任务将来是转存根），挂载点本身永不动。任务完成时 `_prune_tree()` 再兜底扫整棵。
- **空目录不等于没活了**：分享是"要用才转存"，第 2 集还没转存时 `Season 01` 看着就是空的，可它后面还要落文件进来。所以清目录之前必须再问一遍本任务的条目表（`_busy_dirs()`）：这个目录或它下面还有 `pending/linking/queued/downloading/retry/paused/failed` 的条目，目录就留着（`_prune_up()` 遇到直接 `break`，连带保住所有上级；`_prune_tree()` 跳过这一级但继续扫别的分支）。反过来说，只有 `cleaned`/`removed`/`cancelled` 这些"不会再产出文件"的状态才不拦。
- **清扫前先 `stat` 一下**：目录可能已经在上一轮被删了，直接 `fs/remove` 会白挨一个错（假目录还会被当成"空了"再删一次）。
- **转存落点必须按任务名分，不能共用**：天翼的 `save_share` 拿不到新文件号，靠「转存前后各列一次目标目录、取差集」认副本（`TianyiClient.save_share` 的 `before`/`fids`）；夸克、阿里是接口直接回 `save_as_top_fids` / `batch` 里的新 id。所以落点一律是 `<挂载>/<转存目录>/<任务名>/`（任务名唯一），两个任务看同一条分享也各转各的，谁下完谁删自己的树。**别为了省目录把转存目录改成「按分享分」或共用**：天翼那时会认错副本。任务内部是串行的（`schedule()` 逐条 `await self._submit()`），同目录并发不成立。
- **转存副本的删除落点三家不一样，别拿一套逻辑糊过去**：天翼 `DELETE` 进回收站且**占容量**（实测 7.7 GB 副本躺在回收站里，`used` 一点没降；`CLEAR_RECYCLE` 按 fid 彻底删、`EMPTY_RECYCLE` 清空整仓才还容量，所以 `TianyiClient.delete()` 默认删完立刻补一刀）；夸克原生 `file/delete` 进回收站（回收站**不占配额**，2.94 GB 实测删完 `used` 立刻回基线），阿里原生 `recyclebin/trash` 也进回收站但**占容量**（66 MB 实测 `used` 不降，`recyclebin/clear` 才降）。所以 `AliyunClient.delete()` 改成 `POST /v2/file/delete` 硬删；夸克没有"只彻底删指定 fid"的接口（`recycle/remove` 只有 `select_mode=1/3` 清空整个回收站），就不强求。统一入口是 `Worker._drop_cloud()`：先原生删，native 报错再让 OpenList `fs/remove` 代删（两家这样都不进回收站），两条都不成才记 `cloud_state=failed`。

- **天翼 CDN 只放十几条并发连接**：同一条签名地址 8 并发全 206，16 并发有 4 条 403，32 并发有 13 条 403。本项目**不传任何 aria2 调优项**（和 OpenList 一样只给链接，`add_uri` 只带 `dir`/`out`/`header`），连接数归宿主 aria2 的 `aria2.conf`——NAS 上是 `max-connection-per-server=128`、`split=128`。后果要认清：走**本项目直连**（天翼 A1 / B5）时，403 会把唯一 URI 判死，任务停在第 80–97% 报 `errorCode 22 / No URI available.`；走 **OpenList 的 `/d/`**（A2/B2）时，403 只打掉那一段连接，重试会重新 302，同样的 128 连接能跑完（实测峰值 27 条连接、1.28 GB 一次完成）。所以天翼的大文件优先用 OpenList 那条路，或者在它自己的 `aria2.conf` 里把连接数调到 8 左右。2026-11-29 实测两条天翼任务并发（各 8 连接）合计 ~38 MB/s 没有 403——上限是按「一条签名地址」算的，不是按账号或 IP。
- **失败时先把旧 gid 按暂停，再清 gid**：`_fail()` 会先走 `_park_entry()`。不暂停的话，重试会再提交一条新 gid，两条 aria2 任务同时写同一个文件、同时吃 CDN 的并发额度——天翼那边超一点就回 403，重试反而更难成功；NAS 上还会多出一个 `xxx.1.mp4`。
- **aria2 的 JSON-RPC 瞬时不可达不算失败**：`Aria2Error` 带 `transient`（httpx 层的连不上/超时），流水线只跳过这一轮，不记 `attempts`、不改 gid。2026-11-29 实测两条天翼任务并发时 NAS 的 RPC 有两次抖断，旧逻辑把它当失败、三次就把任务判死；改完后同样条件下任务照常跑完。
- **OpenList 给的是驱动 CDN 真链时，本项目改用它自己的 `/d/`**：同一个 `fs/get` 回 `raw_url`（CDN）+ `sign`，本项目按 OpenList 提交时的同一形状拼 `{base}/d/<路径>?sign=<sign>` 交给 aria2（`openlist_api.d_link()`，`sign` 原样不编码，路径 `quote(safe="/")`），两边逐字一致才能对账。理由是 `/d/` 每次被拒都能重新 302 一次，403 只打掉那一段连接；直连 CDN 一旦被拒，aria2 会把唯一 URI 判死，直接 `errorCode 22`。只在「有 sign + 没有 header + host 不是 OpenList 自己」时替换——需要 header 的盘（夸克这类）换了 302 之后带不上凭据。首次替换前用 `Range: bytes=0-0` 探一次 `check_d_link()`，不通过就退回 `raw_url` 并记一条 warn（OpenList 升级改了路由形状时靠它兜底）。
- **`/p/` 的并发与限速都在 OpenList 那边**：`server/common/proxy.go` 对没有 `Concurrency`/`PartSize` 的驱动走「transparent proxy」——一个下游请求换一条到天翼的上游连接，头部和 `Range` 原样转过去，不做多连接分片；OpenList 侧只有 `max_client_download_speed` / `max_server_download_speed` 两个总速限（本机都是 `-1`，不限）。所以 `/p/` 时 CDN 看到的并发 = aria2 开的连接数，跟直连时一样，只是流量多绕一跳 NAS。

## 天翼云盘（189）直连：扫码会话 + 两个必须记住的参数
两个参数缺一个就白费：换会话的 `getSessionForPC.action` **必须带 `appId=8025431004`**（不带回 400 `UserInvalidOpenToken`，看起来像 token 坏了，其实是少个参数）；列目录的返回外层是 **`fileListAO`**（`fileList` 是文件、`folderList` 是目录，必须合并后按 `dir` 区分），按 `data.fileList` 读会永远读到空目录。

- `accessToken` 换不到会话：`GET api.cloud.189.cn/getSessionForPC.action?...&accessToken=<token>` 回 400 `UserInvalidOpenToken`（那是开放平台 token 的位置，网页扫码拿到的不认）。
- `refreshToken.do` 也换不回来（实测回登录错误，让重新扫码）；之前一轮还撞过 `429 Too many requests`（同一 IP 连续刷新会被限）。
- 所以登录成功那一刻的 `sessionKey/sessionSecret`（含 `family*`）才是唯一可用的凭据，必须当场存下来：`data/tianyi_sessions.json`（0600），`TianyiClient` 每次先用它，失效就提示重新扫码。
- 扫码后立即验一次「能不能列目录」（claim 里做），结果直接显示在弹窗上——省得保存完才发现会话没用。

## 保存网盘设置：单盘 PATCH，别整表提交

齿轮里点保存走 `PATCH /api/drives/{key}`，**只提交这一块盘改过/填过的字段**；没提交的字段沿用配置里的值（`settings.patch_drive` 合并，不会发墓碑）。`PUT /api/config` 的 `drives` 数组是「整表替换」语义——没出现的盘会写成墓碑（等于删盘），所以它只留给「加盘 / 删盘 / 改挂载路径」这类真的动了集合的操作。

两道相关的坑：

- **凭据留空 = 没改**。`saveCookie` 只在输入框有内容时才把 `cookie` / `refresh_token` / `access_token` / `authorization` 放进补丁；要清掉凭据走「清空登录凭据」按钮，那才会显式传空串（空串在 `_drive_entry` 里就是清空）。
- **provider 回传的是原始值**。`/api/drives` 每行给 `provider`（按 key 派生的 `provider_code`，本地盘 `vol2` 会派生成 `vol2`）和 `provider_raw`（配置里原样写的东西，本地盘是空串）。页面保存回传 `provider_raw`；后端也留了兜底——`provider` 恰好等于 key 时按「没填」处理，真正的陌生厂商名（`nextcloud`）照样报错。

## 容量退避：四个网盘的异常类型不同，别只捕一家

`_transfer_batch` 里原本写的是 `except QuarkError`——只有夸克会抛这个类型。阿里/天翼/移动
"没空间"时抛的是各自 `AliyunError` / `TianyiError` / `YiyunError`，异常一路冒到
`schedule()` 的兜底 `except Exception` 被记成「队列 … 出错」，条目还在 `pending`，
于是每 5 秒撞一次、没有退避、也没有"一次只探一个"的降级。**任何跨盘的处理都要把四家异常
一起捕**，容量判断再看 `is_capacity_error(message, code)`（四家没有统一错误码，只有夸克给 32003）。

## `probe_only` 是有进无出的开关

"一次只探一个文件"的降级标记 `AccountState.probe_only` 只在撞 32003 时置 True，最早的实现
没有任何地方清它——一次配额错误会让这个账号到重启前都一条一条转。现在 `_transfer_batch`
成功转进一批后 `account.probe_only = False`，`clear_cool()` 只负责冷却计数，两者不要混。

## 可选依赖（fastmcp）在执行期才 import：兜底要包住"调用"，不是包住 import

`web/mcp_routes.py` 的 `build_mcp()` 原本这么写：

```python
try:
    from .mcp_server import build as build_server   # 这句永远成功
except ImportError:
    return None
return build_server(state)                          # 真正的 ImportError 在这里
```

`mcp_server.build()` 里的 `from fastmcp import FastMCP` 是**函数内 import**（为了不装也能用整站），
所以没装 `fastmcp` 时抛异常的是调用那一行，`try` 早退出了。后果：开发机装了 `[mcp]` extra，
本机一路正常；生产机（`pip install -e .` 不带 extra）**整个服务起不来**，日志里只有一条
`ModuleNotFoundError: No module named 'fastmcp'` 的 WARNING 加 traceback，`/` 返回 000。

现在两个 try 分开：import 失败回 None，`build_server()` 抛 ImportError 也回 None。
回归用例 `tests/test_server_bind.py::test_missing_fastmcp_does_not_stop_the_app`。

## 分享列表里的 size 不能全信：装批、进度、容量都别拿它当准

139 的 `getOutLinkInfoV6` 把 `135.mp4`（实际 2,981,883,565 B）报成 `coSize=1466711`
（1.4 MiB），差 2000 倍，回包里也没有第二个尺寸字段。后果有三个，都踩过：

- **装批**：按 1.4 MiB 算，会把远超预计的体积塞进这块盘；
- **进度**：进度条分母是错的（前端本来就优先用 aria2 的 `totalLength`，但任务级汇总还是错的）；
- **容量**：`spend()` 记的支出是错的，账本和真实用量对不上。

现在的处理分两层：

1. 转存后回查目标目录时，用**我们自己盘上**的 size 写回 `entries.size`（`_fix_size()`），
   而且在 `_mark_transferred()` 记账**之前**；读不出大小（0）就保留原值，绝不拿 0 覆盖。
2. **139 连自己盘上副本的元数据也报错**（转存出来的副本在它盘上照样是 1,466,711 B），所以
   第 1 层对 139 无效。真正可信的只有 aria2 拿到的 `totalLength`：poll 每轮比对，差一次改一次
   （`_sync_from_task()`），实测把条目从 1 MB 改成了 2.78 GB。

结论：分享列表只用来"这个文件叫什么、要不要下"，**大小以 aria2 为准**。

## 凭据归 `data/`，`conf/` 只放能公开的基线

网页保存的覆盖层（各盘 Cookie、OpenList 令牌、访问码的口令摘要、页面改过的开关）一度写在
`conf/settings.json`，和 `conf/pool.yaml` 摆在一起。问题不在权限（两个都是 0600），在**语义**：
`conf/` 是「从开发机带过去、能贴进文档、能给人看」的那一层，`pool.yaml` 里就是地址、阈值、容量这些
能公开的东西；凭据混在里面，一次随手 `scp conf/` 或贴一段配置就带出去了。`data/` 才是「本机自己的
用户数据」——已经有 `pool.db`、`logs/`、扫码会话，凭据放这里归属一致，`rsync` 与 `.gitignore`
两道都天然挡着。

所以：`DEFAULT_SETTINGS_PATH = DATA_DIR / "settings.json"`（`infra/config.py`），仍是稀疏覆盖层 +
0600、`PAN_DL_SETTINGS` 可整体指到别处。老部署升级时把 `conf/settings.json` 搬过去就行。

顺带一条：`conf/pool.yaml` 里现在只有 OpenList 地址（令牌在覆盖层），但历史版本里放过令牌，且
文件曾是 0644——**这台机器上凡是可能装过令牌的配置文件都该 0600**，现在两处都是 600。
