# 天翼云盘（tianyi）

> 一句话：挂载里的文件能本项目直连（个人云与家庭云都验过），分享链接三条路都通了——转存取链（B1/B2）、**不转存直读分享（B5，已接进任务流程）**。

## 凭据

| 项目 | 现在 |
| --- | --- |
| 要什么 | 扫码登录后的会话（`sessionKey` + `sessionSecret` 那一套） |
| 从哪来 | 网盘页齿轮弹窗里「扫码登录天翼云盘」（`pool/tianyi_login.py` + `netdisk_login_routes.py`，`QR_ONLY` 已含 tianyi）；会话存 `data/tianyi_sessions.json` |
| 会话文件不见了还能用吗 | 能。设置里有 `access_token`/`refresh_token` 时，运行时用 `getSessionForPC.action` 现换 |
| 家庭云呢 | `getSessionForPC` 一起发 `familySessionKey`/`familySessionSecret`，同一份会话就能读家庭云（新号没有家庭云时这两个字段为空，客户端直接说"没有家庭云会话"） |
| 换会话的关键参数 | `appId=8025431004` **必须带**，不带回 `UserInvalidOpenToken` |
| 本项目会去借 OpenList 的吗 | 不会（只会读存储的 `addition` 借 `family_id`/`root_folder_id`，不改它） |

## OpenList 里的存储

| 驱动 | 挂载路径 | 状态 | root_folder_id | Web 代理 |
| --- | --- | --- | --- | --- |
| `189CloudPC` | `/薛成韵-天翼云盘-个人云` | work | `324021227310277158` | **关**（2026-11-29 16:0x 用户关掉） |
| `189CloudPC` | `/薛成韵-天翼云盘-家庭云` | work | `124991227300323785` | **关** |

代理关掉之后 `fs/get` 给的是**驱动直给的天翼 CDN 真链**（`media-*-ctyunxs.cn`，带 `x-amz-*` 签名），字节完全不经过 OpenList；`/d/` 入口仍然是 302 一跳（见下面 A2 的依据），`/p/` 这条路要等存储重新打开「Web 代理」才存在。

## A1–B8 进展

只剩一个条件：**谁给 aria2 的链接**（本项目 / OpenList）。来源由系列说明（A 是挂载盘、B 是分享），是否转存只在 B 系列出现；「入口是 CDN 还是 `/d/`、字节经不经 OpenList」都是这一列的后果——本项目给就一定是 CDN 真链，OpenList 给就一定是 `/d/…?sign=`，302 还是转发由它自己定。见 [`../channels.md`](../channels.md) 第三节。

表里只剩 A1/A2 与 B1/B2/B5/B6：`A3`、`B3`、`B7` 已并入 A2/B2/B6——代理开没开不改变「谁给链接」，只改变 OpenList 收到 `/d/` 之后的行为；`A4`、`A5–A8`、`B4`、`B8` 本来就不成立。

### A 系列：OpenList 挂载盘里的文件

| 编号 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- |
| A1 | 本项目 | ✅ | 真机（2026-11-29）：扫码会话 → 列目录 → `getFileDownloadUrl` → 302 到 `media-*-ctyunxs.cn` → `Range` 回 206；再上传 8 KiB 文件建任务，`via=tianyi` 下完（`cleaned`）。家庭云同一套（2026-11-29 16:2x）：`/family/file/listFiles.action` 列出 1 KB 探针 → `/family/file/getFileDownloadUrl.action` → 302 → `Range bytes=0-99` 回 **206** | — |
| A2 | OpenList | ✅ | 个人云与家庭云两条存储都验过；2026-11-29 关代理后复测：`fs/get` 直接给 `media-*.ctyunxs.cn` 直链、`Range` 206，`/d/` 回 302 到同一 CDN 跟随后 206；开代理时同一条 `/d/` 由它转发（任务 `158c9d79be66`，`via=proxy`） | 两条存储现在都是 `web_proxy=false`，转发形态暂时不存在，要用得去 OpenList 打开代理 |

### B 系列：网盘分享链接

| 编号 | 是否转存 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- | --- |
| B1 | 转存 | 本项目 | ✅ | 真机（2026-11-29）任务 `dbdb3a9aa471`：分享 `QrAJbeZjaIBn` → 列清单 25 个文件 → `SHARE_SAVE` 转存 `S00E93` → `getFileDownloadUrl?dt=3` → 302 → entry `via=tianyi`、`cloud_fid` 有值。大文件复测 `466a51b72924`（`S00E96`，1.85 GB）：转存约 7 s，下载 **约 20 MB/s、100 s 下完**，副本随完成删掉 | — |
| B2 | 转存 | OpenList | ✅ | 真机 `53f21e0537d2`：`link_mode=openlist` → 交给 OpenList 换链 → `via=proxy`；代理关着时同一条 `/d/` 会 302 到 CDN（`via=direct`） | 想复测整条任务链就跑一条 `link_mode=openlist` 的小文件分享 |
| B5 | 不转存 | 本项目 | ✅ | 协议层：自己的会话调 `getFileDownloadUrl.action` 带 `{fileId, dt:1, shareId}` → 302 → `Range` 206（`0-1023/4445233482`）；匿名 400 `InvalidSessionKey`，`dt=3&flag=1` 反而 400。任务层（2026-11-29 16:1x）：新增 `link_mode=share`，`_link_shared_direct()` 直接按 `share_fid` 取链、不建目录不转存，`_cleanup_cloud()` 对这条模式只标「没副本可删」；`tests/test_share_direct.py` 10 项 | 已用真分享跑完 1.28 GB（任务 `1429bbd60857`） |
| B6 | 不转存 | OpenList | ✘ | 已确认（2026-11-29）：本机 OpenList 94 个驱动里 `189` 只有 `189Cloud` / `189CloudPC` / `189CloudTV` 三条**个人盘**驱动，没有天翼分享驱动 | 整格作废 |

## 实测记录

- **2026-11-29 16:2x 关代理后的三条实测**：① 个人云传 1 KB `.pan_download_probe_302.bin` → `fs/get` 给 `media-…ctyunxs.cn` 驱动直链（`sign` 46 字符、`header` 空）→ `Range 0-99` 206、`Range 1023-1023` 206；② `{OL}/d/…?sign=` → **302** 到同一 CDN → 206；③ 家庭云传 1 KB → `/family/file/listFiles.action` 列得出 → `/family/file/getFileDownloadUrl.action` → 302 → `Range 0-99` 206（`bytes 0-99/1024`）。三个探针文件都已删掉，两条挂载现在只有 `pan_download/`（个人云）/ 空（家庭云）。
- **2026-11-29 B1/B2（分享转存）**：探针 `.agent/probe_tianyi_share_e2e.py` 全链路先在协议层跑通（取票 → 摊平 25 个文件 → 建探针目录 → 转存 `S00E93`（1284849127 B）→ 副本 fid `625153289658045988` → 直链 631 字符 → `Range` 206 → 删副本与目录 → 根目录复查干净）。应用层再跑三条真任务：`dbdb3a9aa471`（B1）、`53f21e0537d2`（B2 → `via=proxy`）、`ec4127521926`（B1 复跑，验证新的彻底删除）。都在转存后立刻 pause + purge，云端 `cloud:1, cloud_failed:0`。
- **2026-11-29 两个真 bug**：① `POST /api/jobs/{id}/purge` 500——`_purge_cloud` 用 `client.api.list_dir(root_fid)` 探活，而 `TianyiClient` 只有 `list_files`；补 `list_dir` 别名 + 回归测试。② 天翼的删除只把文件挪进回收站，**回收站占容量**（见下条）。
- **2026-11-29 回收站占容量**：个人云 `total=30 GB`、活文件 0.07 GB，但 `used` 报到 **7.75 GB**——差额全在回收站。`POST /portal/createBatchTask.action` 带 `{"type":"EMPTY_RECYCLE"}` 清掉 15 个条目后 `used` 回 **0.02 GB**；另验过按 fid 定向彻底删（`CLEAR_RECYCLE` + `taskInfos`）也成立，所以 `TianyiClient.delete()` 默认删完立刻彻底删，`empty_recycle()` 留给网页上的「清空回收站」按钮。
- **2026-11-29 A3（`/p/` 转发）**：`web_proxy` 两条存储打开 → 传 28 B 文件 → 任务 `158c9d79be66`（临时关 `direct`）→ entry `via=proxy`、`url_host=192.168.1.100:5255`、28/28 字节。**结论：A3 通**，代价是流量全过 NAS。
- **2026-11-29 A1 / A2 / 复核**：A1 换会话 → 列目录 → 换下载地址 → 302 → `Range` 206 → 8 KiB 文件 `via=tianyi` 下完；A2 两条存储各 66 B 文件 `fs/get` → 206 → `via=direct`；直连自检绿（`我的文件` 7 项、样本 `4.jpg`、host `media-sxxa-qyneimeng-person.nm8oss.ctyunxs.cn`）。两条存储容量都是 **30 GB**（`32212254720` 字节，按 1024 算；以前按 `1e9` 写成 32.21 GB）。

- **2026-11-29 B5（不转存直读分享）真机**：job `1429bbd60857`「天翼B5自检」，分享 `QrAJbeZjaIBn` 里挑 `S00E93`（1284849127 B），`link_mode=share` → `_link_shared_direct()` → entry `via=tianyi`、`url_host=media-qhxn-fj-home.qh6oss.ctyunxs.cn`、`cloud_fid` 为空、云端没有转存目录、NAS 落在 `pan_download/tianyi-root/Season 1/`。第一次跑时 aria2 连接数太大被 CDN 403 顶回（连挂 5 个 gid 到 97%），给 `*.ctyunxs.cn` 加 8 连接上限后**一次跑完**，`done/total = 1284849127/1284849127`。

- **2026-11-29 22:2x 转存路径大文件实测**：`466a51b72924`（`S00E96`，1852927092 B）→ `SHARE_SAVE` 转存约 7 s → `getFileDownloadUrl?dt=3` → 302 → 稳定 **约 20 MB/s**、100 s 下完（1.85 GB），完成后副本与转存目录都清掉，云端 `pan_download` 为空。同一条分享的 B5（不转存）此前 1.28 GB 也一次跑完；两条路的速度上限一样，都是 CDN 那边给的。
- **2026-11-29 23:1x 跨进程重启续传**：job `31c7c37b3cf0`（B5，`S02E14`，2612226287 B）下到 1561559040 B / 8 条连接 / 46.9 MB/s 时 `pkill` 服务再起，新进程按 DB 里的 gid 接上同一条 aria2 任务继续下，最终 `completed` + `cleaned`，总字节一致。期间 aria2 的 RPC 抖断过一次，旧逻辑把它当失败、多提交了一条 gid（NAS 上多出 `…HiveWeb.1.mp4`），已改成「失败先暂停旧 gid、瞬时不可达不记 attempts」。
- **2026-11-29 23:2x 两条并发**：`S02E18`（2936976039 B）与 `S02E13`（4445233482 B）同时开，各 8 条连接、18–24 MB/s（合计约 38 MB/s），全程没有 403；`S02E18` 正常 `completed`，`S02E13` 因上面那次 RPC 抖断被判死（当时还没修），修后 `retry-failed` 一次即 `completed`。两个任务与 NAS 上的 24 GB 测试文件都已清掉。
- **2026-11-29 22:2x 副本的并发上限**：`.agent/probe_transfer_limits.py` 把 `S00E96` 转存到临时目录后测同一条签名地址——**8 并发 8×206、16 并发 16×206、32 并发 22×206 + 10×403**；分享直链那边是 16 并发 12×206 + 4×403。即「转存」不解除并发限制，只是多一份盘位副本、多几秒转存。

## 已知坑

- **`appId=8025431004`**：换会话漏了这个参数就 `UserInvalidOpenToken`，跟凭据过期长得一样。
- **家庭云是另一套路径**：`/family/file/listFiles.action` 与 `/family/file/getFileDownloadUrl.action`，签名用 `familySessionKey`，并且**每个请求都要带 `familyId`**；根目录是存储 `addition.root_folder_id`（`124991227300323785`），别拿个人云的 `-11` 去套。家庭云没开会话时 `familySessionKey` 为空，别当成"文件没了"。
- **列目录返回是 `fileListAO`**：里面才是 `fileList` + `folderList` 两拨。
- **分享 `getFileDownloadUrl` 的参数组合是反的**：带 `{fileId, dt:1, shareId}` 能取，带 `dt=3&flag=1` 反而 400；`shareId` 要内部 id（`share_info` 里的那个长数字），不是链接里的 `code`——服务刚重启、缓存是空的时候必须当场问一次，少了它天翼回 **400**。
- **天翼 CDN 对同一条签名地址的并发连接有上限**（实测 8 条全 206、16 条里 4 条 403、32 条里 13 条 403）：aria2 开太多连接会被 403 顶回来，连接全被拒后它报 `errorCode 22 / No URI available.`，文件停在 97% 那种地方。本项目默认只交链接（跟 OpenList 一样，连接数归宿主 aria2.conf），只有这条盘在 `settings.json` 里填了 `"connections": 8`，提交时才带上 `max-connection-per-server=8` / `split=8`（`pipeline.submit_options(drive)`）；实测 1.28 GB 的 `S00E93` 一次跑完，界面上 `conn` 停在 8。**转存出来的副本也一样**（16 并发稳、32 并发有 403），转存并不解除这个限制。
- **`listShareDir` 必须同时给 `fileId` 和 `shareDirFileId`**（同一个值），少一个就 400 `InvalidArgument`。
- **`/open/**` 系列要 AccessToken 签名**（`AccessToken`+`Timestamp`+`Signature`+`Sign-Type:1`），我们客户端只有 SessionKey/Signature 那套——建目录用 `/createFolder.action`、批处理用 `/portal/createBatchTask.action`。
- **转存是异步批处理且不回新 fid**：只能轮 `checkBatchTask` 到 `taskStatus=4`，新副本靠「转存前后各列一次目录、用 id 差集」认出来；服务端会忽略你传的 `fileName`。
- **回收站占容量**：`DELETE` 只是挪进回收站；彻底删要补 `CLEAR_RECYCLE`（按 fid）或 `EMPTY_RECYCLE`（整仓）。`EMPTY_RECYCLE` 的包装留在 `tianyi_api.empty_recycle()`，网页上没有按钮（做过一版，会连用户自己删的东西一起清，已删掉）。
- **`web_proxy` 是另一个开关**：它不决定「下载方式」（那是 `webdav_policy`，天翼默认 `302_redirect`），只决定 `fs/get` 给 `/p/` 还是驱动直链/`/d/`。
- **分享页对 >1 GiB 单文件引导装客户端**：那是网页端的偷懒，API 侧带 `shareId` 一样能取链（B5 已验）。

## 下一步

1. **家庭云作为本项目的一条盘**：账号层已经认 `family_id`（`tianyi_account.py` 的 `family` 分支、`borrowed_family()`），`settings.py` 也能存这个字段，但**网盘页没有填它的地方**、`data/settings.json` 里也没有对应的 drive 条目——现在家庭云只能经 OpenList（A2）用，A1 与转存落点都还没接。
2. **家庭云分享（待定）**：家庭云自己的文件已验证可直连；家庭云里的分享链接还没样本（天翼家庭云的分享接口与个人云分享不是同一套）。用户 2026-11-29 定：**先待定**，不找样本、不实现。
3. **带提取码的分享没验过**：`share_token()`/`share_list()` 都吃 `access_code`，但至今跑的都是无码分享；有码的分享要真机验一次（码对/码错的文案）。
4. ~~跨进程重启续传~~：**已验**（2026-11-29 23:1x，job `31c7c37b3cf0` 下到 1.56 GB 时重启，新进程按 DB 里的 gid 接上同一条 aria2 任务续完）。
5. **`web_proxy` 要不要给某条存储打开**：开 = 多一条转发形态（原 A3/B3，流量过 NAS），关 = A2 是 302 或驱动直链（最快）。天翼现在是关的。

## 代码锚点

- 协议：[`tianyi_api.py`](../../src/server/pandl/api/tianyi_api.py)（换会话 / 列目录 / `getFileDownloadUrl` / 家庭云 `list_family`、`family_download_url`；HMAC-SHA1 签名；分享 `share_info`/`share_list`/`walk_share`/`save_share`/`delete`/`share_download`）
- 账号壳：[`tianyi_account.py`](../../src/server/pandl/pool/tianyi_account.py)（挂载路径 → 起始目录三档候选；`family_id` 决定走家庭云；`borrowed_family()` 从存储 `addition` 借家庭编号）
- 会话存储：[`session_store.py`](../../src/server/pandl/infra/session_store.py)（`data/tianyi_sessions.json`）
- 流水线分派：[`pipeline.py`](../../src/server/pandl/pool/pipeline.py) 的 `SHARE_POOLS` / `SHARE_DRIVERS` / `SHARE_VIA` / `LINK_MODE_SHARE` / `_link_shared_direct()` / `_share_client()`
- 能力表：[`providers.py`](../../src/server/pandl/api/providers.py) 的 `ADAPTERS["tianyi"]`（`direct=True`、`shares=True`、`share_transfer=True`、`share_direct=True`）
- 容量：[`tianyi_api.py`](../../src/server/pandl/api/tianyi_api.py) 的 `capacity(family=False)` → `GET /portal/getUserSizeInfo.action`，回 `cloudCapacityInfo`（个人云）与 `familyCapacityInfo`（家庭云）两块，按挂载点有没有 `family_id` 选块——两块盘各 30 GiB，混用会对不上。
- 测试：[`tests/test_tianyi_direct.py`](../../tests/test_tianyi_direct.py)、[`tests/test_tianyi_share.py`](../../tests/test_tianyi_share.py)、[`tests/test_share_direct.py`](../../tests/test_share_direct.py)、[`tests/test_tianyi_family.py`](../../tests/test_tianyi_family.py)
