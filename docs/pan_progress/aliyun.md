# 阿里云盘（aliyun）

> 一句话：挂载里的文件能本项目直连（视频类拿不到链、自动回退 OpenList），分享只能「转存 → 取链」；「不转存直接拿分享直链」已实测作废（老接口 `410 Gone`、分享上下文被 `share_link` 权限组挡成 `403`）。

## 凭据

| 项目 | 现在 |
| --- | --- |
| 要什么 | 官方 OpenAPI 的 `refresh_token` |
| 从哪来 | 网盘页齿轮弹窗里「扫码登录阿里云盘」，存 `data/settings.json`（0600）；旧域名 `auth.aliyundrive.com` 与新域名 `auth.alipan.com` 都能换票 |
| 本项目会去借 OpenList 的吗 | **不会**，只用自己存的那份 `refresh_token` |
| 刷新 | `AliyunClient` 内存里缓存 `access_token`，过期前 120 秒自动换；换出来的 JWT `customJson.scope` 固定一串 `DRIVE.ALL,FILE.ALL,SHARE.ALL,…`，`clientId: pJZInNHN2dZWk8qg` |
| 失效表现 | `AliyunAuthError` → 文案「阿里云盘的 refresh_token 过期了，去网盘页重新扫码」 |
| 起始目录从哪来 | 借 OpenList 同挂载存储的 `addition.root_folder_id`（`borrowed_start()`），配置里手填 `root_fid` 时优先用它 |
| 账号类型 | 用户账号是**免费账号**：`/v2/user/get` 回 `role: "user"`、`permission: null`、`expired_at: 0`。会员专属接口一律别指望 |

## OpenList 里的存储

| 驱动 | 挂载路径 | 状态 | root_folder_id |
| --- | --- | --- | --- |
| `AliyundriveOpen` | `/薛成韵-阿里云盘` | work | `666447570190f6c7ba1349bebf41e13aa7f1f98b`（= `alist共享`） |

⚠️ 驱动名是 **`AliyundriveOpen`**，不是 `Aliyundrive`。本项目找转存落点时按"一族驱动名"匹配（`SHARE_DRIVERS["aliyun"] = ("Aliyundrive", "AliyundriveOpen")`），当初只写 `Aliyundrive` 就匹配不上、转存悄悄退回账号根。

## A1–B8 进展

只剩一个条件：**谁给 aria2 的链接**（本项目 / OpenList）。来源由系列说明（A 是挂载盘、B 是分享），是否转存只在 B 系列出现；「入口是 CDN 还是 `/d/`、字节经不经 OpenList」都是这一列的后果——本项目给就一定是 CDN 真链，OpenList 给就一定是 `/d/…?sign=`，302 还是转发由它自己定。见 [`../channels.md`](../channels.md) 第三节。

表里只剩 A1/A2 与 B1/B2/B5/B6：`A3`、`B3`、`B7` 已并入 A2/B2/B6——代理开没开不改变「谁给链接」，只改变 OpenList 收到 `/d/` 之后的行为；`A4`、`A5–A8`、`B4`、`B8` 本来就不成立。

### A 系列：OpenList 挂载盘里的文件

| 编号 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- |
| A1 | 不对用户开放 | ✘ | 真机：上传 8 MiB `.bin` → 建任务 → aria2 用 `cn-beijing-data.aliyundrive.net` 直链下完（`via=aliyun`、8388608/8388608、`cleaned`）；2026-11-29 复核：同目录 20 B txt 拿到 `cn-hangzhou-data.aliyundrive.net` 且 `Range` 206 | 视频类（`category=video`）网页通道给空 `url`/空 `cdn_url`（5 个 mkv 全试过，`method=GET`、`punish_flag=0`）→ 记 warn 后回退 A2，不算失败；体检按钮先挑非视频文件当样本。**2026-12-01 起关闭这一档**（`api/providers.py` 的 `direct_off`）：同一块盘混两套口径容易误判，配置里硬开会被拒 |
| A2 | OpenList | ✅ | `fs/get` 的 `raw_url` 直连 CDN（`via=direct`）；代理开着时同一条 `/d/` 由它转发（`via=proxy`）：4160 B 任务「阿里代理自检」与 4.9 GB mkv 的 `Range: bytes=0-1023`（206）都验过 | 这条存储现在 `web_proxy=false`，字节不过 OpenList；要转发形态就去 OpenList 打开代理，同一条 `/d/` 会变成 `/p/` |

### B 系列：网盘分享链接

| 编号 | 是否转存 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- | --- |
| B1 | 转存 | 本项目 | ✅ | 真机（2026-11-29）：`9YYVg9NWKmr` 的 66.6 MB zip、`bJnzTju4Ra8` 的 1.1 MB mp4 各建一条任务 → 转存到 `alist共享/pan_download/<任务名>/` → `via=aliyun` 下完 → 副本删 → 转存目录清空 | 视频/超大文件的副本也可能空 `url`（见下「视频不给直链」），这时自动回退 B2，不再算任务失败 |
| B2 | 转存 | OpenList | ✅ | 转存后副本在**自己盘**里，走 `fs/get` 出链（`via=direct`，落在 `dl1-v6.aliyundrive.cloud`）；代理开着时同一条 `/d/` 由它转发（64 B 的 `.txt` 验过 `via=proxy`） | 想不用 OpenList 换链就用 B1 |
| B5 | 不转存 | 本项目 | ⛔ | 已实测结案（见下「B5 实测记录」）：老接口 `410 Gone`，分享上下文取 `get_download_url` 一律 `403 Forbidden … APIs share_link`，分享元信息接口全 404 | 整格作废；官方只给"保存到我的网盘" |
| B6 | 不转存 | OpenList | ⛔ | 决定不做（2026-11-29）。不转存直接拿分享直链这条路在阿里没有可用入口（B5 同因：老接口 410、分享上下文 403），不再尝试 | — |

## B5 实测记录（2026-11-29，整格作废）

目的：确认「阿里分享链接 → 不转存 → 本项目直接取直链」能不能做。结论：**不能**；但同一个账号「转存 → 取直链」完全可用。

| 请求 | 结果 |
| --- | --- |
| `POST /v2/share_link/get_share_token`（`{share_id, share_pwd}`） | 200，正常拿到 `share_token`（`expires_in: 7200`），**没有分享标题字段** |
| `POST /adrive/v2/file/list_by_share` | 200，能正常列分享目录 |
| `POST /v2/file/get_share_link_download_url`（老分享直链，OpenList 的 `AliyundriveShare` 用的就是它） | **410 Gone**，空 body，`server: istio-envoy`，无 `x-request-id` → 路由已下线 |
| `POST /v2/file/get_download_url` + `x-share-token`（body 带/不带 `share_id`、带/不带 `drive_id`） | **403** `{"code":"Forbidden","message":"User not authorized to operate on the specified APIs share_link"}` |
| 同上，换 `X-Canary`（`client` 试 web / android / ios × `app` 试 adrive / share × `version` 试 v1.0.0 / v2.3.1 / v5.0.0 / v6.2.3）、换三台 host（`api.alipan.com` / `api.aliyundrive.com` / `pdsapi.aliyundrive.com`）、`share_id` 放 query | 一律同样的 403 |
| `POST /v2/share_link/get_share_by_anonymous`、`/adrive/v2/share_link/get_share_info`、`/adrive/v1.0/…` | 404（路由都没了） |
| 同一个 `get_download_url`，目标是**自己盘**里的文件 | 200（非视频给真链；视频给空 `url`，即 A1 的降级） |

403 与文件类型/体积无关：66 MB zip（`9YYVg9NWKmr`）、几百字节 `.txt`（`sTdL3zSRiPo`）、1.1 MB mp4（`bJnzTju4Ra8`）都是同一句权限错。反查网页端 bundle（`g.alicdn.com/aliyun-drive-fe/aliyun-drive/6.2.3-share/share/bundle.js`）：分享页下载按钮走的就是 `/file/get_download_url`，老接口在 bundle 里已不存在，请求还带 `x-signature`（WASM 签名）+ `x-device-id`（`cna` cookie）——权限组这关过不去，逆签名也没用。

## 转存这条路（B1/B2 的依据）

1. 取票：`POST /v2/share_link/get_share_token`。
2. 列分享：`POST /adrive/v2/file/list_by_share`，头带 `x-share-token`，marker 分页。
3. 建目录：`POST /adrive/v2/file/create`（`type: "folder"`、`check_name_mode: "refuse"`）→ 201；同名再建返回同一 `file_id` + `exist: true`，所以可以反复调。
4. 转存：`POST /adrive/v3/batch` + `requests[].url = "/file/copy"`，body 带 `{file_id, share_id, to_drive_id, to_parent_file_id, auto_rename}`，头带 `Authorization` + `x-share-token`。**外层 HTTP 200 不代表成功**，真正的结果看内层 `responses[].status`（201 才算转存成功）。
5. 取链：新 fid 走普通 `POST /v2/file/get_download_url`（`{drive_id, file_id, expire_sec: 14400}`）→ 200，地址落在 `cn-beijing-data.aliyundrive.net`。
6. 清理：`POST /v2/file/delete`（`{drive_id, file_id}`）→ 回 `{}`，**彻底删除、不进回收站**，文件和目录（连带整棵）都吃。回收站那条路 `POST /v2/recyclebin/trash` 还在，只是不用：阿里的回收站**占容量**。

## 已知坑

- **开了 Web 代理，`raw_url` 就是 `/p/`**：存储开关 `web_proxy: true` 一开，`fs/get` 返回的 `raw_url` 不再指 CDN，而是它自己的 `/p/<路径>?sign=`。此时 A2（不过 OpenList 流量）实际不存在，本项目按 `via=proxy` 记录（`_via_of()` 比对 host 与 OpenList 地址）。要拿回 CDN 直链就把开关关掉。

- **分享没有标题接口**：`get_share_by_anonymous` / `get_share_info` 全 404，分享网页是 CSR、`<title>` 恒为「阿里云盘分享」。所以标题只能造：根上只有一个文件就用它的名字（去掉扩展名），否则「阿里分享 <分享号>」。
- **内层 status**：`/adrive/v3/batch` 外层 200 而内层 400/403 是常态（配额不足、目标目录非法）。只看外层会误判成功。
- **`list_by_share` 限流**：比自家目录严得多，连着翻页就撞 `TooManyRequests`（`code` 是空的，只有 message 里有 `rule:TooManyRequests`）。客户端已按 1s/2s/4s 退避重试。
- **直链必须用裸客户端取**：带上 API 客户端那套默认头（`Origin: https://www.aliyundrive.com` + `x-canary` + `Content-Type: application/json`）去 GET 下载地址会回 403（9952 字节 XML）；裸 httpx + 只给 `Referer`/`User-Agent` 就是 206。所以交给 aria2 的 header 只有这两样。
- **回收站占容量，所以必须彻底删**：`POST /v2/recyclebin/trash` 把副本丢进回收站后 `used` 不降（实测 24.559 → 转存 66 MB → 24.625 → 删进回收站仍 24.625 → `POST /v2/recyclebin/clear` 清空才回到 24.281）。所以 `AliyunClient.delete()` 走 `POST /v2/file/delete` 硬删，`trash()` 只留给手工恢复。`delete()` 成功回的是空 body（不是 JSON），别当解析失败。
- **OpenList 删阿里存储也不进回收站**：`fs/remove` 对这个驱动是彻底删（删完回收站仍是空的），所以流水线在原生删除报错时用它兜底。
- **驱动名要给一族**：`Aliyundrive` / `AliyundriveOpen` 都可能是 OpenList 里的名字。
- **`/adrive/v1.0/batch` 是 404**，必须 `v3`；少 `resource` 字段会回 `ValidateException: Field resource is required`。
- **视频/超大文件不给直链，副本也一样**：`get_download_url` 对视频只回空 `url`。早先以为「转存后同一条路能下」，2026-11-29 22:52 的真机否掉了：分享 `5X6avUUGoSS` 转存出来的 7.84 GB 4K mp4（副本 `cloud_fid=6b0c3c10…`），`url`/`cdn_url` 仍全空、`method=GET`、`punish_flag` 空——不是分享上下文的问题，是这条网页通道对视频/超大文件一律不批发。所以分享那条路也补了和挂载一样的降级：`_link_share()` 收到 `AliyunNoLink` 就记一条 warn（「…这个文件改走 OpenList 流量」）再交给 `_link_transferred()`。同一个文件的副本上 `fs/get` 给出的是 `dl1-v6.aliyundrive.cloud` 直链、`Range: bytes=0-0` 回 206，能下。真机复核（2026-11-29 23:03）：同一条任务点「重试」→ warn 一条后 `已提交 aria2（直链）`，条目 `via=direct`、`host=dl1-v6.aliyundrive.cloud`、15 连接、1.2–1.5 MB/s 往 7.84 GB 走。


## 下一步

1. ~~A3/B3~~ 已验完（2026-11-29，存储开了 Web 代理）：A3 4160 B、B3 64 B，都是 `via=proxy`。
2. ~~B6/B7~~ 已定**不做**（2026-11-29）：不转存直接拿分享直链在阿里没有可用入口，不再为这两格找路。
3. 剩下的都是体验：分享标题现在靠猜，考虑建任务时把分享根的目录名记进 `jobs.note`，别让用户看到「阿里分享 9YYVg9NWKmr」。

## 代码锚点

- 协议：[`aliyun_api.py`](../../src/server/pandl/api/aliyun_api.py)（`download_headers()`、`drive_id()`、`list_dir()`、`find_fid()`、`download_url()`、`share_token()`、`share_list()`、`share_root()`、`walk_share()`、`ensure_dir()`、`save_share()`、`delete()` 硬删 / `trash()` 进回收站）
- 账号壳：[`aliyun_account.py`](../../src/server/pandl/pool/aliyun_account.py)（`resolve()` 三档起点、`acquire()`、`download(fid)`、`home_fid`、`borrowed_start()`）
- 流水线：[`pipeline.py`](../../src/server/pandl/pool/pipeline.py) 的 `SHARE_DRIVERS` / `SHARE_VIA` / `_share_provider()` / `_share_client()` / `_share_error()` / `_drop_cloud()`（原生删 → OpenList 兜底）；`_link()` 里的 `== "aliyun"` 分支
- 能力表：[`providers.py`](../../src/server/pandl/api/providers.py) 的 `ADAPTERS["aliyun"]`（`shares=True`、`direct=True`、`share_transfer=True`）
- 容量：[`aliyun_api.py`](../../src/server/pandl/api/aliyun_api.py) 的 `capacity()` → `POST /adrive/v1/user/driveCapacityDetails`（`v1`，不是 `v1.0`），回 `drive_total_size` / `drive_used_size`，单位字节。2026-12-05 实测 105 GiB 总 / 22.61 GiB 已用，与 OpenList 一致；OpenList 的 `mount_details` 会滞后约 3 分钟，所以队列只把它当兜底。
- 测试：[`tests/test_aliyun_share.py`](../../tests/test_aliyun_share.py)（取票/摊平/内层 status/限流退避/转存落点/清理顺序/B2 交给 OpenList）、[`tests/test_aliyun_direct.py`](../../tests/test_aliyun_direct.py)、[`tests/test_aliyun_login.py`](../../tests/test_aliyun_login.py)
- 探针：`.agent/probe_api*.py`（分享链每个接口的形状）、`.agent/probe_aliyun_share_e2e.py`（端到端）
