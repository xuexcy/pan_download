# 移动云盘（mobile）

> 一句话：挂载（A1/A2）与分享（B1/B2/B5）都真机验过；B6 结案 `✘`（OpenList 那条要另建一条 Type=share 的存储，本项目不接）。

## 凭据

| 项目 | 现在 |
| --- | --- |
| 要什么 | 扫码登录后的 `authorization`（`Basic base64("pc:<手机号>:<token>")`），比 Cookie 更稳 |
| 从哪来 | 网盘页齿轮弹窗里扫码，凭据存 `conf/settings.json`（0600）；登录逻辑在 `pool/yiyun_login.py` |
| 现状 | 客户端已写（`api/yiyun_api.py`、`pool/yiyun_account.py`），能力表 `direct=True`、`shares=True`；A1 与 B1/B2/B5 都真机跑过任务 |
| 起始目录 | 借 OpenList 同挂载存储的 `addition.root_folder_id`（`borrowed_start()`），配置里手填 `root_fid` 时优先用它 |

## OpenList 里的存储

| 驱动 | 挂载路径 | 状态 | root_folder_id |
| --- | --- | --- | --- |
| `139Yun` | `/薛成韵-中国移动云盘` | work | `FpkudalwjqSX` |

（早前 `providers.py` 里写过"这块盘在 OpenList 里的挂载本身也还没通"，那是旧状况；现在挂载是 work，A2 已真机验过。）

## A1–B8 进展

只剩一个条件：**谁给 aria2 的链接**（本项目 / OpenList）。来源由系列说明（A 是挂载盘、B 是分享），是否转存只在 B 系列出现；「入口是 CDN 还是 `/d/`、字节经不经 OpenList」都是这一列的后果——本项目给就一定是 CDN 真链，OpenList 给就一定是 `/d/…?sign=`，302 还是转发由它自己定。见 [`../channels.md`](../channels.md) 第三节。

表里只剩 A1/A2 与 B1/B2/B5/B6：`A3`、`B3`、`B7` 已并入 A2/B2/B6——代理开没开不改变「谁给链接」，只改变 OpenList 收到 `/d/` 之后的行为；`A4`、`A5–A8`、`B4`、`B8` 本来就不成立。

### A 系列：OpenList 挂载盘里的文件

| 编号 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- |
| A1 | 本项目 | ✅ | 真机（2026-11-29）：扫码得到 288 字符 `authorization` → 自检 `Range: bytes=0-1023` 回 206 → 建任务「移动直连自检」4096 B，`via=yiyun`、`done=4096/4096`、`cleaned` | 视频/大文件未单测（139 暂无降级路径） |
| A2 | OpenList | ✅ | 2026-11-28：传 66 B 文件 → `fs/get` → `Range` 206 → 任务 `via=direct` 下完；代理没开，转发形态还没验 | 要转发形态得先在 OpenList 给这条存储打开「Web 代理」 |

### B 系列：网盘分享链接

| 编号 | 是否转存 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- | --- |
| B1 | 转存 | 本项目 | ✅ | 真机（2026-12-02）：分享 `2wFGvEyvXaLro` 里 14034 B 的 xlsx → 转存进 `pan_download/<任务名>/…` → 个人云 `file/getDownloadUrl` 取链 → `via=yiyun`、14034/14034、`cleaned`、转存副本已删 | 视频/大文件未单测；同名重复转存会在云端多一份 `_日期_时间` 副本（服务端自动改名） |
| B2 | 转存 | OpenList | ✅ | 真机（2026-12-02）：同一条分享 → 转存 → OpenList `fs/get` 取链 → `via=direct`、14034/14034、`cleaned`；**取链前要逐级 refresh**（见「已知坑」） | 同上 |
| B5 | 不转存 | 本项目 | ✅ | 真机（2026-12-02）：`link_mode=share` → `dlFromOutLinkV3` 带账号与提取码取预签名链 → `via=yiyun`、14034/14034、`cleaned`（云端本来就没副本） | 预签名链 15 分钟过期，大文件必须靠 aria2 单链接连续下完 |
| B6 | 不转存 | OpenList | ✘ | OpenList 的 `139` 驱动确实支持分享（`Type=share` + `LinkID`），但要**另建一条 Type=share 的 139Yun 存储**才看得见分享内容；本项目只读现有挂载盘，不建存储 | 结案：不接 |

## 实测记录

- **2026-11-28 A2**：`/薛成韵-中国移动云盘` 里放 66 B 文件 → `fs/get` 拿 `raw_url` → `Range` 回 206 → 真机任务 `via=direct`、66/66、`cleaned`。
- **A1 已真机跑通（2026-11-29）**：4096 B 任务 `via=yiyun`，直链 host `ykj-eos-dg5-01.eos-dongguan-6.cmecloud.cn`；`file/list` 的根 fid 必须是 `/`（传 `-11` 报 `请求参数不合法(00010002)`）。
- **全链路实测（2026-12-02，`.agent/probe_139_share_job.py`，真 OpenList + 真 aria2 + 临时库）**：分享 `2wFGvEyvXaLro`（标题「动漫 漫画 软件教程」、owner 19005069368）里最小的 14034 B xlsx，分别跑 B1/B2/B5 三个真任务，全部 `cleaned`、aria2 报 `completedLength=14034 status=complete`，收尾后「我的云盘根目录里的 pan_download」为空。
- **分享接口一个个试出来的（2026-12-02，`.agent/probe_139_share.py`、`probe_139_share2.py`、`probe_139_transfer.py`、`probe_139_link.py`）**：列分享 `getOutLinkInfoV6`、取链 `dlFromOutLinkV3`、转存 `createOuterLinkBatchOprTask` + `queryBatchOprTaskDetail`、建目录 `file/create`、清理 `file/batchDelete` 全部在真分享上通过；转存返回的是 `data.taskID`（大写 ID），任务详情里 `contentList.idRspInfo[{srcId, rstId, reason}]` 直接给出新副本 fid。

## 分享这条路怎么走（写入 `yiyun_api.py`）

1. **列分享**：`POST https://share-kd-njs.yun.139.com/yun-share/richlifeApp/devapp/IOutLink/getOutLinkInfoV6`，body 里 `linkID` / `passwd` / `pCaID`（根是字符串 `root`，不是 `/`）。响应是加密信封：`base64(iv + AES-128-CBC/PKCS7(明文 JSON))`，key 是 ASCII `PVGDwmcvfs1uV3d1`。
2. **转存**：`createOuterLinkBatchOprTask`（`taskType=1`，`msisdn` 是自己的手机号，`ownerAccount` 是分享 owner，`newCatalogID` 是自己的目标目录）→ 轮 `queryBatchOprTaskDetail` 到 `taskStatus=2`。
3. **取链**：转存后走个人云 `file/getDownloadUrl`；不转存（B5）走 `dlFromOutLinkV3`，body 必须带 `account`（空就报 `200000400`）。
4. **清理**：`file/batchDelete` 删转存根目录，139 会递归删。
5. **默认下法**：移动两条路都通，所以网盘账号的齿轮里多一格「分享默认下法」（`DriveConf.share_default`：`transfer` / `direct` / 空）。新建分享任务时「是否转存」的默认值就取它；空着按厂商说法默认转存，选过「不转存」以后建任务就先给不转存。

## 已知坑

- 分享链接有两套域名（`yun.139.com`、`caiyun.139.com`），识别已经在 `api/shares.py` 里覆盖。
- **分享接口与个人云不是一套**：域名 `share-kd-njs.yun.139.com/yun-share`、请求体要 AES 加密、**不需要 `mcloud-sign`**；个人云才要 `Basic` + `mcloud-sign`。别把两边的 header 抄混。
- **分享树根是 `pCaID="root"`**，`""` / `"0"` / `"/"` 都要归一成它；个人云的根才是 `/`。
- **刚转存出来的目录 OpenList 看不见**：转存是拿 139 接口直接建的，OpenList 缓存里没有。只 refresh 最后一级父目录不够（它按路径逐段解析），`_ol_warm()` 现在从挂载点往下逐级 `list_dir(refresh=True)`——修之前 B2 必报 `failed get link: 资源不存在(00010010)`。
- **同名文件重复转存会多出一份**：139 在目标目录重名时自动改名成 `<原名>_<日期>_<时间>`，不会覆盖；同一个任务重试前先看 `transfer_fid` 缓存，别重复转。
- 移动云盘的接口签名方式与天翼/夸克都不同，真要写新接口时别照抄任何一家。
- OpenList 侧状态偶尔会掉（存储状态不是 work 时 A2 会明确报错），先看网盘页那行的联通状态。
- 分享直链是 S3 预签名（`X-Amz-Expires=900`），15 分钟后失效；aria2 中途断了要重新取链（重试走的就是这条路）。
- **分享清单里的 `coSize` 会报小**：`2mknYYEZQeneb` 里那个 `135.mp4` 清单写 `1466711` 字节，CDN 的 `Content-Range` 却是 `bytes 0-0/2981883565`。进度别信清单（前端 `entryTotal()` 用 aria2 的 `totalLength`），也别拿它算空间。
  **已处理（2026-12-06）**：两层——①转存回查时用我们自己盘上的 size 写回（`_fix_size()`），但 139 自己盘上副本的元数据也是错的，这层对它无效；②最终以 aria2 的 `totalLength` 为准（`_sync_from_task()` 每轮比对，差一次改一次），实测把条目从 1 MB 改成 2.78 GB。

## 下一步

1. **视频 / 大文件**：已验到 2.98 GB（分享 `2mknYYEZQeneb` 的 `135.mp4`，清单还把它写小了）：B1 转存后走个人云直链、B5 走 `dlFromOutLinkV3` 预签名，两次都完整下完（`completedLength=2981883565`，`status=complete`）。再大就没口径了。
2. **带提取码的分享**：接口吃 `passwd`，但真机跑的都是无码分享；要一条有码的验一次（码对能列、码错时的文案）。
3. **B6** 已结案 `✘`，不用再查。

## 代码锚点

- 协议：[`yiyun_api.py`](../../src/server/pandl/api/yiyun_api.py)（个人云：`calc_sign()`、`qryRoutePolicy`、列目录、`download_url()`；分享：`share_token()`、`share_root()`、`walk_share()`、`save_share()`、`share_download()`、`ensure_dir()`、`delete()`，加密走 `infra/aes.py` 的 `cbc_encrypt`/`cbc_decrypt`）
- 登录：[`yiyun_login.py`](../../src/server/pandl/pool/yiyun_login.py)、[`yiyun_login_api.py`](../../src/server/pandl/api/yiyun_login_api.py)（扫码 + `refresh_authorization()`）
- 账号壳：[`yiyun_account.py`](../../src/server/pandl/pool/yiyun_account.py)（`acquire()`、`share_download()`、`borrowed_start()`）
- 流水线：[`pipeline.py`](../../src/server/pandl/pool/pipeline.py) 的 `VIA_YIYUN`、`provider_code == "mobile"` 分支、`SHARE_DRIVERS["mobile"]`、`_ol_warm()`
- 链接识别：[`shares.py`](../../src/server/pandl/api/shares.py) 的 `_mobile`
- 能力表：[`providers.py`](../../src/server/pandl/api/providers.py) 的 `ADAPTERS["mobile"]`（`shares=True`、`direct=True`、`share_transfer=True`、`share_direct=True`）
- 容量：[`yiyun_api.py`](../../src/server/pandl/api/yiyun_api.py) 的 `capacity()` → `POST https://user-njs.yun.139.com/user/disk/quota/detail`（另一个域，不带 `/hcy`；`userDomainId` 传空串也认），回 `data.diskSize` / `data.freeDiskSize`，**单位 MB**（51200 = 50 GiB）。
- 回收站：**待定，且不许替用户清**。`file/batchDelete` 是否进回收站、回收站占不占配额都没验证过；里面可能有非本项目的文件，所以不做任何「清空回收站」的动作。
- 测试：[`tests/test_shares.py`](../../tests/test_shares.py)（识别）、[`tests/test_providers.py`](../../tests/test_providers.py)（能力表口径）、[`tests/test_yiyun_share.py`](../../tests/test_yiyun_share.py)（分享协议 + 流水线，假服务器）
